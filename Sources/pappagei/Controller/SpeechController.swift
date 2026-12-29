import SwiftUI
import AppKit

@MainActor
final class SpeechController: ObservableObject {
    static let shared = SpeechController()

    enum Status: Equatable {
        case starting, connecting, ready, speaking, paused, error(String)
    }

    @Published private(set) var status: Status = .starting
    @Published private(set) var statusText = "Starte pappagei ..."
    @Published var customVoices: [CustomVoice] = []
    @Published var selectedVoice: String = ""        // id of an own voice
    @Published var speed: Double = 1.0
    @Published var clipboardMode: Bool = false

    /// The most recent real utterance (clipboard, selection or bridge). This is
    /// what "save as audio file" exports; voice previews do not touch it.
    @Published private(set) var lastText: String = ""

    /// Snapshot that fully determines an export of the current text: the text
    /// plus the voice that would be used right now.
    var exportSource: ExportSource? {
        lastText.isEmpty ? nil
            : ExportSource(text: lastText, voice: selectedVoice)
    }

    private let client = TTSClient()
    private let audio = AudioPlayer()
    private let sidecar = SidecarProcess()
    private var hotKey: GlobalHotKey?
    private var pauseHotKey: GlobalHotKey?
    private var speakTask: Task<Void, Never>?
    private var healthWatchTask: Task<Void, Never>?
    private var speakBridgeTask: Task<Void, Never>?

    private static let healthFailureLimit = 6     // x 5 s interval = ~30 s outage
    private static let backendRestartLimit = 3
    private var clipboardTimer: Timer?
    private var lastClipboardChange = 0
    private var errorClearWork: DispatchWorkItem?

    // Current utterance, kept for progress display and for resuming the
    // pipeline at a sentence boundary after an audio device change.
    private var currentSentences: [String] = []
    private var playedSentences = 0
    private var currentVoice = ""
    private var currentSpeed = 1.0

    private init() {
        load()
    }

    var menuBarSymbol: String {
        switch status {
        case .speaking: return "speaker.wave.3.fill"
        case .paused: return "pause.circle"
        case .error: return "exclamationmark.triangle"
        default: return "bird"
        }
    }

    var isBusy: Bool { [.speaking, .paused].contains(status) }

    // MARK: lifecycle

    func onLaunch() {
        AppLog.log("onLaunch; trusted=\(AccessibilityPermission.isTrusted); backend=\(sidecar.backendPath); installed=\(sidecar.isInstalled)")
        ActiveAppTracker.shared.start()
        guard sidecar.isInstalled else {
            if sidecar.sourcesPresent {
                // Sources are there but the venv is broken (machine migration,
                // Python update): point at the repair path instead of "missing".
                showBackendDefect()
            } else {
                status = .error("Backend fehlt")
                statusText = "Backend nicht gefunden: \(sidecar.backendPath)"
            }
            return
        }
        sidecar.start()
        hotKey = GlobalHotKey(keyCode: GlobalHotKey.keyR,
                              modifiers: GlobalHotKey.controlShift) { [weak self] in
            self?.toggleSpeakSelection()
        }
        pauseHotKey = GlobalHotKey(keyCode: GlobalHotKey.keyP,
                                   modifiers: GlobalHotKey.controlShift) { [weak self] in
            guard let self, self.isBusy else { return }
            self.pauseResume()
        }
        startClipboardWatch()
        audio.setRate(speed)
        audio.onInterruption = { [weak self] in self?.resumeAfterAudioInterruption() }
        Task {
            await waitUntilReady()
            // Always watch from here on -- even if the sidecar died during
            // startup, the watchdog owns restarting and the defect verdict.
            startHealthWatchdog()
            startSpeakBridge()
        }
    }

    /// Receive read requests handed to the sidecar by the browser extension
    /// (or any local tool) and run them through the normal speak pipeline.
    private func startSpeakBridge() {
        speakBridgeTask?.cancel()
        speakBridgeTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                guard let cmd = await self.client.nextSpeakCommand() else {
                    // Backend away (restarting); ease off and try again.
                    try? await Task.sleep(for: .seconds(2))
                    continue
                }
                switch cmd.action {
                case "speak":
                    guard let text = cmd.text, !text.isEmpty else { break }
                    if [Status.starting, .connecting].contains(self.status) { break }
                    AppLog.log("speak bridge -> read \(text.count) chars")
                    self.speak(text: text)
                case "stop":
                    AppLog.log("speak bridge -> stop")
                    self.stop()
                default:
                    break       // "none": poll timeout, just loop
                }
            }
        }
    }

    /// The output device changed mid-utterance; scheduled audio is gone.
    /// Restart the pipeline at the first sentence that has not fully played.
    private func resumeAfterAudioInterruption() {
        guard isBusy else { return }
        AppLog.log("audio route changed -> resume at sentence \(playedSentences + 1)")
        speakTask?.cancel()
        speakTask = Task { [weak self] in
            guard let self else { return }
            await self.runPipeline(from: self.playedSentences)
        }
    }

    func shutdown() {
        speakBridgeTask?.cancel()
        healthWatchTask?.cancel()
        speakTask?.cancel()
        audio.stop()
        sidecar.stop()
    }

    @discardableResult
    private func waitUntilReady(announce: String = "Verbinde mit der Leitstelle ...") async -> Bool {
        status = .connecting
        statusText = announce
        for _ in 0..<60 {                       // about 30 s, then report the reason
            if Task.isCancelled { return false }
            guard sidecar.isRunning else {
                // Dead process: report failure fast instead of polling on. The
                // health watchdog decides whether to restart or to declare the
                // backend defective.
                AppLog.log("waitUntilReady: sidecar not running")
                return false
            }
            if let h = await client.health(timeout: 3) {
                if h.loaded {
                    await refreshVoices()
                    status = .ready
                    statusText = "Bereit"
                    return true
                }
                if !h.detail.isEmpty { statusText = h.detail }
            }
            try? await Task.sleep(for: .milliseconds(500))
        }
        // Not fatal: the watchdog switches back to ready once speaking works.
        status = .error("leitstelle")
        return false
    }

    private func showBackendDefect() {
        AppLog.log("backend defect shown (\(sidecar.backendPath))")
        status = .error("backend")
        statusText = "Backend defekt - bitte ./install.sh erneut ausführen (\(sidecar.backendPath))"
    }

    /// Keep an eye on the sidecar and restart it if it goes away mid-session
    /// (crash, kill). One task, no reentrancy.
    private func startHealthWatchdog() {
        healthWatchTask?.cancel()
        healthWatchTask = Task { [weak self] in
            var failures = 0
            var attempts = 0
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                guard let self, !Task.isCancelled else { return }
                let processAlive = self.sidecar.isRunning
                if processAlive, let h = await self.client.health(timeout: 3) {
                    failures = 0
                    attempts = 0
                    if h.loaded {
                        // Heal a stale error state once speaking works again.
                        if case .error = self.status {
                            await self.refreshVoices()
                            self.status = .ready
                            self.statusText = "Bereit"
                        }
                    } else if !self.isBusy {
                        self.errorClearWork?.cancel()
                        self.status = .error("leitstelle")
                        self.statusText = h.detail
                    }
                    continue
                }
                failures = processAlive ? failures + 1 : Self.healthFailureLimit
                guard failures >= Self.healthFailureLimit else { continue }
                failures = 0
                attempts += 1
                AppLog.log("health watchdog: backend down (process \(processAlive ? "alive" : "gone")), restart \(attempts)/\(Self.backendRestartLimit)")
                self.speakTask?.cancel()
                self.audio.stop()
                self.status = .connecting
                self.statusText = "Backend wird neu gestartet ..."
                self.sidecar.stop()
                try? await Task.sleep(for: .seconds(Double(min(8, 2 * attempts))))
                self.sidecar.start()
                if await self.waitUntilReady(announce: "Backend wird neu gestartet ...") {
                    attempts = 0
                } else if attempts >= Self.backendRestartLimit {
                    AppLog.log("health watchdog: giving up after \(attempts) restarts")
                    self.showBackendDefect()
                    return
                }
            }
        }
    }

    func refreshVoices() async {
        guard let v = await client.voices() else { return }
        customVoices = v.custom
        if !v.custom.contains(where: { $0.id == selectedVoice }) {
            selectedVoice = v.custom.first?.id ?? ""
            save()
        }
    }

    @discardableResult
    func importVoice(name: String, path: String, transcript: String?) async -> Bool {
        guard let v = await client.importVoice(name: name, audioPath: path,
                                               transcript: transcript) else {
            return false
        }
        await refreshVoices()
        selectedVoice = v.id
        save()
        return true
    }

    func deleteVoice(_ id: String) async {
        _ = await client.deleteVoice(id: id)
        await refreshVoices()       // also moves the selection off a deleted voice
    }

    // MARK: speaking

    func toggleSpeakSelection() {
        if isBusy {
            stop()
        } else if AccessibilityPermission.isTrusted {
            speakSelection()
        } else {
            // No Accessibility granted: still useful system-wide by reading the clipboard.
            speakClipboard()
        }
    }

    func speakSelection() {
        AppLog.log("speakSelection; status=\(status); trusted=\(AccessibilityPermission.isTrusted)")
        if status != .ready && !isBusy {
            return
        }
        let voice = selectedVoice
        let speed = self.speed
        speakTask?.cancel()
        speakTask = Task { [weak self] in
            guard let self else { return }
            let captured = await TextCaptureCoordinator.shared.capture()
            guard let text = captured, !text.isEmpty else {
                AppLog.log("speakSelection: capture leer (trusted=\(AccessibilityPermission.isTrusted))")
                self.statusText = AccessibilityPermission.isTrusted
                    ? "Kein Text markiert"
                    : "Bitte Bedienungshilfen erlauben"
                return
            }
            await self.run(text: text, voice: voice, speed: speed)
        }
    }

    /// Sample sentence for voice previews in the manager window.
    static let previewText = "Hallo, dies ist eine Hörprobe von pappagei."

    func speak(text: String) {
        speak(text: text, voice: selectedVoice)
    }

    /// Speak with an explicit voice (used by per-voice previews); the selection
    /// in the menu stays untouched. Previews pass `isPreview: true` so the short
    /// sample text does not become the export source.
    func speak(text: String, voice: String, isPreview: Bool = false) {
        speakTask?.cancel()
        speakTask = Task { [weak self] in
            guard let self else { return }
            await self.run(text: text, voice: voice, speed: self.speed,
                           recordAsSource: !isPreview)
        }
    }

    // MARK: clipboard mode (works everywhere, no Accessibility needed)

    private func startClipboardWatch() {
        lastClipboardChange = NSPasteboard.general.changeCount
        clipboardTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.checkClipboard() }
        }
    }

    /// Pasteboard types that mark a copy as not-for-consumption: concealed
    /// (password managers) or transient (our own restore, clipboard tools).
    private static let sensitivePasteboardTypes: [NSPasteboard.PasteboardType] = [
        .init("org.nspasteboard.ConcealedType"),
        .init("org.nspasteboard.TransientType"),
    ]

    private func checkClipboard() {
        let pasteboard = NSPasteboard.general
        let change = pasteboard.changeCount
        guard change != lastClipboardChange else { return }
        lastClipboardChange = change
        guard clipboardMode else { return }
        if ClipboardWatchGuard.isSuppressed { return }
        if pasteboard.availableType(from: Self.sensitivePasteboardTypes) != nil {
            AppLog.log("clipboard changed -> concealed/transient, skip")
            return
        }
        if [Status.starting, .connecting].contains(status) { return }
        guard let text = pasteboard.string(forType: .string), !text.isEmpty else { return }
        AppLog.log("clipboard changed -> read \(text.count) chars")
        speak(text: text)
    }

    func speakClipboard() {
        let pasteboard = NSPasteboard.general
        lastClipboardChange = pasteboard.changeCount
        guard let text = pasteboard.string(forType: .string), !text.isEmpty else {
            statusText = "Zwischenablage leer"
            return
        }
        speak(text: text)
    }

    func applyRate() {
        audio.setRate(speed)
    }

    private func run(text: String, voice: String, speed: Double,
                     recordAsSource: Bool = true) async {
        let sentences = SentenceSegmenter.segments(for: text)
        guard !sentences.isEmpty else { return }
        // Only real utterances become the export source; previews stay out.
        if recordAsSource { lastText = text }
        currentSentences = sentences
        playedSentences = 0
        currentVoice = voice
        currentSpeed = speed
        AppLog.log("synth start: \(text.count) chars, \(sentences.count) sentences, voice=\(voice.isEmpty ? "default" : voice), rate=\(speed)")
        await runPipeline(from: 0)
    }

    /// Synthesize and play the current utterance sentence by sentence, starting
    /// at `startIndex` (greater than 0 when resuming after a device change).
    /// A look-ahead throttle keeps at most two sentences synthesized beyond
    /// what has actually played, so pause stays cheap and stop wastes little.
    private func runPipeline(from startIndex: Int) async {
        let sentences = currentSentences
        let n = sentences.count
        status = .speaking
        statusText = n > 1 ? "Liest vor (Satz \(min(startIndex + 1, n)) von \(n))" : "Liest vor ..."
        audio.setRate(currentSpeed)   // tempo is a playback time-stretch, the pitch stays
        audio.begin()
        let voiceArg = currentVoice.isEmpty ? nil : currentVoice
        var failuresInARow = 0
        for i in startIndex..<n {
            while i - playedSentences > 2 {
                if Task.isCancelled { return }
                try? await Task.sleep(for: .milliseconds(100))
            }
            if Task.isCancelled { return }
            do {
                try await client.synthesizeStream(text: sentences[i], voice: voiceArg) { [audio] data in
                    audio.enqueue(data)
                }
                failuresInARow = 0
            } catch {
                // Stopping (or starting a new utterance) cancels this task; URLSession
                // reports that as URLError.cancelled, not CancellationError -- so key
                // off the cancellation itself and never treat it as a failure.
                if Task.isCancelled || (error as? URLError)?.code == .cancelled {
                    return
                }
                AppLog.log("synth error sentence \(i + 1)/\(n): \(error)")
                failuresInARow += 1
                // A network-level error means the backend is gone (the watchdog
                // takes over); repeated synthesis errors are equally hopeless.
                if error is URLError || failuresInARow >= 3 {
                    audio.stop()
                    status = .error("synthese")
                    statusText = (error as? TTSClient.ServerError)?.message ?? "Fehler bei der Synthese"
                    scheduleErrorAutoClear()
                    return
                }
            }
            // Marker even after a failed sentence, so progress and the resume
            // index stay consistent with what was scheduled.
            audio.scheduleMarker { [weak self] in
                Task { @MainActor in self?.sentencePlayed(i) }
            }
        }
        audio.endStream()
        // All bytes are in; stay "speaking" until the audio has actually finished
        // playing, so pause and stop stay usable for the whole utterance.
        while !audio.isDrained {
            if Task.isCancelled { return }
            try? await Task.sleep(for: .milliseconds(80))
        }
        if status == .speaking {
            status = .ready
            statusText = "Fertig"
        }
    }

    private func sentencePlayed(_ index: Int) {
        playedSentences = max(playedSentences, index + 1)
        let n = currentSentences.count
        if status == .speaking && n > 1 && playedSentences < n {
            statusText = "Liest vor (Satz \(playedSentences + 1) von \(n))"
        }
    }

    func pauseResume() {
        switch status {
        case .speaking: audio.pause(); status = .paused; statusText = "Pausiert"
        case .paused: audio.resume(); status = .speaking; statusText = "Liest vor ..."
        default: break
        }
    }

    func stop() {
        speakTask?.cancel()
        speakTask = nil
        audio.stop()
        status = .ready
        statusText = "Bereit"
    }

    /// A one-off synthesis error shouldn't brand the menu-bar icon (warning triangle)
    /// forever; return to a normal, usable state after a short delay.
    private func scheduleErrorAutoClear() {
        errorClearWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            MainActor.assumeIsolated {
                guard let self else { return }
                if case .error = self.status {
                    self.status = .ready
                    self.statusText = "Bereit"
                }
            }
        }
        errorClearWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 4, execute: work)
    }

    func quit() {
        shutdown()
        NSApp.terminate(nil)
    }

    // MARK: persistence

    private func load() {
        let d = UserDefaults.standard
        if let v = d.string(forKey: "voice") { selectedVoice = v }
        let s = d.double(forKey: "speed")
        if s > 0 { speed = s }
        clipboardMode = d.bool(forKey: "clipboardMode")
    }

    func save() {
        let d = UserDefaults.standard
        d.set(selectedVoice, forKey: "voice")
        d.set(speed, forKey: "speed")
        d.set(clipboardMode, forKey: "clipboardMode")
    }
}
