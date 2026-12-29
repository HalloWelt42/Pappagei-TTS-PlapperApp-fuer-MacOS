import Foundation

struct Health: Codable {
    let status: String
    let loaded: Bool            // Leitstelle reachable and offering the speech service
    let detail: String          // why speaking is not possible right now, else empty
    let sample_rate: Int
}

struct CustomVoice: Codable, Identifiable, Hashable {
    let id: String
    let name: String
    let ref_audio: String
    let ref_text: String?
}

struct VoicesResponse: Codable {
    let custom: [CustomVoice]
}

struct SpeakCommand: Codable {
    let action: String      // "speak", "stop" or "none" (poll timeout)
    let text: String?
}

private struct SynthBody: Encodable {
    let text: String
    let voice: String?
}

private struct ImportBody: Encodable {
    let name: String
    let audio_path: String
    let transcript: String?
}

private struct ExportBody: Encodable {
    let text: String
    let voice: String?
    let format: String?
}

private struct TitleBody: Encodable { let text: String }
private struct TitleResult: Decodable { let title: String? }

/// A finished audio file plus the metadata the app shows and saves with.
struct ExportResult {
    let data: Data
    let format: String       // "mp3" or "wav" (what the server actually produced)
    let duration: Double     // seconds
    let sampleRate: Int
}

/// Talks to the local sidecar. /synthesize is consumed as a byte stream so audio
/// starts playing while the rest is still being generated.
final class TTSClient: NSObject, URLSessionDataDelegate {
    private let base = URL(string: "http://\(SidecarProcess.host):\(SidecarProcess.port)")!
    private lazy var streamSession = URLSession(configuration: .default, delegate: self, delegateQueue: nil)

    private let lock = NSLock()
    private var onData: [Int: (Data) -> Void] = [:]
    private var onDone: [Int: (Error?) -> Void] = [:]
    private var statusOK: [Int: Bool] = [:]
    private var errorBody: [Int: Data] = [:]

    /// An error answer of the sidecar; the message is meant for the user.
    struct ServerError: Error {
        let message: String

        init(message: String) { self.message = message }

        init(body: Data) {
            struct Answer: Decodable { let detail: String }
            message = (try? JSONDecoder().decode(Answer.self, from: body))?.detail ?? "Fehler bei der Synthese"
        }
    }

    /// The Leitstelle may have to start the speech service or let another job
    /// finish first, so waiting for the first audio must not time out early.
    private static let speechTimeout: TimeInterval = 900

    func health(timeout: TimeInterval = 60) async -> Health? {
        var req = URLRequest(url: base.appending(path: "health"))
        req.timeoutInterval = timeout
        guard let (data, _) = try? await URLSession.shared.data(for: req) else { return nil }
        return try? JSONDecoder().decode(Health.self, from: data)
    }

    func voices() async -> VoicesResponse? {
        guard let data = try? await get("voices") else { return nil }
        return try? JSONDecoder().decode(VoicesResponse.self, from: data)
    }

    func importVoice(name: String, audioPath: String, transcript: String?) async -> CustomVoice? {
        let body = ImportBody(name: name, audio_path: audioPath, transcript: transcript)
        guard let data = try? await post("voices/import", body: body) else { return nil }
        return try? JSONDecoder().decode(CustomVoice.self, from: data)
    }

    func deleteVoice(id: String) async -> Bool {
        var req = URLRequest(url: base.appending(path: "voices/\(id)"))
        req.httpMethod = "DELETE"
        guard let (_, resp) = try? await URLSession.shared.data(for: req) else { return false }
        return (resp as? HTTPURLResponse)?.statusCode == 200
    }

    /// Long-poll the speak bridge (browser extension and other local tools
    /// drop their read requests there). Returns nil when the backend is away.
    func nextSpeakCommand() async -> SpeakCommand? {
        var req = URLRequest(url: base.appending(path: "speak/next"))
        req.timeoutInterval = 35        // server side holds for up to 25 s
        guard let (data, _) = try? await URLSession.shared.data(for: req) else { return nil }
        return try? JSONDecoder().decode(SpeakCommand.self, from: data)
    }

    /// Render the whole text into a finished audio file (WAV or MP3). Unlike
    /// `synthesizeStream`, this returns once the complete file is ready. The
    /// timeout is deliberately generous: long texts take a while, and the whole
    /// body arrives at the end, so a short idle timeout would abort a valid run.
    func exportAudio(text: String, voice: String?, format: String?) async throws -> ExportResult {
        var req = URLRequest(url: base.appending(path: "export"))
        req.httpMethod = "POST"
        req.timeoutInterval = 3600
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONEncoder().encode(
            ExportBody(text: text, voice: voice, format: format)
        )
        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw ServerError(message: "keine Antwort vom Dienst")
        }
        guard http.statusCode == 200 else {
            throw ServerError(body: data)
        }
        let fmt = http.value(forHTTPHeaderField: "X-Audio-Format") ?? "wav"
        let duration = Double(http.value(forHTTPHeaderField: "X-Audio-Duration-Seconds") ?? "") ?? 0
        let rate = Int(http.value(forHTTPHeaderField: "X-Audio-Sample-Rate") ?? "") ?? 24000
        return ExportResult(data: data, format: fmt, duration: duration, sampleRate: rate)
    }

    /// Ask for a short title. Best-effort: returns nil when anything goes wrong,
    /// so the caller can simply leave the title empty.
    func generateTitle(text: String) async -> String? {
        var req = URLRequest(url: base.appending(path: "title"))
        req.httpMethod = "POST"
        req.timeoutInterval = 40
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        guard let body = try? JSONEncoder().encode(TitleBody(text: text)) else { return nil }
        req.httpBody = body
        guard let (data, _) = try? await URLSession.shared.data(for: req) else { return nil }
        let title = (try? JSONDecoder().decode(TitleResult.self, from: data))?.title?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (title?.isEmpty ?? true) ? nil : title
    }

    /// Stream synthesized PCM. `onChunk` is called as bytes arrive; the call
    /// returns when the stream completes (or throws on error).
    func synthesizeStream(
        text: String,
        voice: String?,
        onChunk: @escaping (Data) -> Void
    ) async throws {
        var req = URLRequest(url: base.appending(path: "synthesize"))
        req.httpMethod = "POST"
        req.timeoutInterval = Self.speechTimeout
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONEncoder().encode(SynthBody(text: text, voice: voice))
        let task = streamSession.dataTask(with: req)
        let id = task.taskIdentifier
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
                lock.lock()
                statusOK[id] = true
                onData[id] = onChunk
                onDone[id] = { err in
                    if let err { cont.resume(throwing: err) } else { cont.resume() }
                }
                lock.unlock()
                task.resume()
            }
        } onCancel: {
            task.cancel()
        }
    }

    // MARK: URLSessionDataDelegate

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask,
                    didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        let ok = (response as? HTTPURLResponse).map { $0.statusCode == 200 } ?? true
        lock.lock(); statusOK[dataTask.taskIdentifier] = ok; lock.unlock()
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        lock.lock()
        let ok = statusOK[dataTask.taskIdentifier] ?? true
        let handler = onData[dataTask.taskIdentifier]
        if !ok { errorBody[dataTask.taskIdentifier, default: Data()].append(data) }
        lock.unlock()
        if ok { handler?(data) }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        let id = task.taskIdentifier
        lock.lock()
        let ok = statusOK[id] ?? true
        let done = onDone[id]
        onData[id] = nil
        onDone[id] = nil
        statusOK[id] = nil
        let body = errorBody.removeValue(forKey: id) ?? Data()
        lock.unlock()
        if !ok && error == nil {
            done?(ServerError(body: body))
        } else {
            done?(error)
        }
    }

    // MARK: helpers

    private func get(_ path: String) async throws -> Data {
        let (data, _) = try await URLSession.shared.data(from: base.appending(path: path))
        return data
    }

    private func post<T: Encodable>(_ path: String, body: T?) async throws -> Data {
        var req = URLRequest(url: base.appending(path: path))
        req.httpMethod = "POST"
        if let body {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONEncoder().encode(body)
        }
        let (data, _) = try await URLSession.shared.data(for: req)
        return data
    }
}
