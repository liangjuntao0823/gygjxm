import Foundation
import UIKit
import AVFoundation
import CoreImage
import CryptoKit

/// 房源媒体上传前的本地压缩/转码工具。
/// 只做本地处理，不包含任何云端存储 SDK、签名或上传逻辑；
/// 处理结果由 HouseRemoteClient 走服务器 HTTP 上传。

final class CancellationFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false
    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
    func cancel() {
        lock.lock()
        value = true
        lock.unlock()
    }
}

/// 媒体诊断明细独立存储：不再把每个转码/上传步骤平铺进主操作日志。
/// 业务日志通过 diagnosticGroup 关联一次保存或重试，点开后再查看这些细节。
struct MediaDiagnosticEvent: Codable, Identifiable, Hashable {
    var id: UUID
    var date: Date
    var groupID: String
    var room: String
    var stage: String
    var result: String
    var detail: String
}

enum MediaDiagnosticBook {
    private static let key = "mediaDiagnosticEvents.v1"
    private static let maxEvents = 1200
    private static let lock = NSLock()
    private static var activeGroupID: String?
    private static var activeRoom = ""

    static func beginSession(room: String) -> String {
        let id = UUID().uuidString
        lock.lock()
        activeGroupID = id
        activeRoom = room
        lock.unlock()
        return id
    }

    static func endSession(_ groupID: String?) {
        guard let groupID else { return }
        lock.lock()
        if activeGroupID == groupID {
            activeGroupID = nil
            activeRoom = ""
        }
        lock.unlock()
    }

    static func append(stage: String, result: String, detail: String) {
        let context = currentContext()
        let event = MediaDiagnosticEvent(
            id: UUID(), date: Date(), groupID: context.groupID, room: context.room,
            stage: stage, result: result, detail: detail)
        lock.lock()
        var events = loadLocked()
        events.insert(event, at: 0)
        if events.count > maxEvents { events = Array(events.prefix(maxEvents)) }
        saveLocked(events)
        lock.unlock()
    }

    static func all() -> [MediaDiagnosticEvent] {
        lock.lock()
        defer { lock.unlock() }
        return loadLocked()
    }

    static func events(groupID: String) -> [MediaDiagnosticEvent] {
        guard !groupID.isEmpty else { return [] }
        return all().filter { $0.groupID == groupID }
    }

    private static func currentContext() -> (groupID: String, room: String) {
        lock.lock()
        defer { lock.unlock() }
        return (activeGroupID ?? "", activeRoom)
    }

    private static func loadLocked() -> [MediaDiagnosticEvent] {
        guard let data = SharedBridge.defaults.data(forKey: key),
              let events = try? JSONDecoder().decode([MediaDiagnosticEvent].self, from: data) else {
            return []
        }
        return events
    }

    private static func saveLocked(_ events: [MediaDiagnosticEvent]) {
        guard let data = try? JSONEncoder().encode(events) else { return }
        SharedBridge.defaults.set(data, forKey: key)
    }
}

/// 房源媒体诊断日志：只记录本机处理阶段、耗时和错误码，不记录 Token/密码。
/// 明细进入独立诊断簿，由对应房源操作日志点击展开。
enum MediaTrace {
    private static let lock = NSLock()
    private static var activeMediaCount = 0

    static func beginMediaActivity() {
        lock.lock(); activeMediaCount += 1; lock.unlock()
    }

    static func endMediaActivity() {
        lock.lock(); activeMediaCount = max(0, activeMediaCount - 1); lock.unlock()
    }

    static var hasActiveMediaActivity: Bool {
        lock.lock(); defer { lock.unlock() }
        return activeMediaCount > 0
    }

    @MainActor
    static func lifecycle(_ phase: String) {
        guard hasActiveMediaActivity else { return }
        #if APP_EXTENSION
        event("App生命周期", detail: "\(phase)，分享扩展不读取 UIApplication 后台时间")
        #else
        func remainingText() -> String {
            let remaining = UIApplication.shared.backgroundTimeRemaining
            return remaining.isFinite
                ? String(format: "%.0f秒", remaining)
                : "系统未给出有限值（前台读取时常见，不代表可无限后台运行）"
        }
        event("App生命周期", detail: "\(phase)，后台剩余时间=\(remainingText())")
        if phase.contains("后台") {
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 500_000_000)
                event("App后台时间", detail: "进入后台0.5秒后剩余=\(remainingText())")
            }
        }
        #endif
    }

    @MainActor
    static func beginBackgroundTask(name: String) -> MediaBackgroundTask {
        let task = MediaBackgroundTask(name: name)
        event("申请短时后台任务", detail: name)
        return task
    }

    static func event(_ stage: String, result: String = "进行中", detail: String = "") {
        let message = detail.isEmpty ? stage : "\(stage)｜\(detail)"
        print("[MediaTrace] \(result) \(message)")
        MediaDiagnosticBook.append(stage: stage,
                                   result: result,
                                   detail: String(message.prefix(500)))
    }

    static func duration(_ start: Date) -> String {
        String(format: "%.1f秒", Date().timeIntervalSince(start))
    }
}

@MainActor
final class MediaBackgroundTask {
    #if !APP_EXTENSION
    private let lock = NSLock()
    private var identifier: UIBackgroundTaskIdentifier = .invalid
    #endif

    init(name: String) {
        #if !APP_EXTENSION
        identifier = UIApplication.shared.beginBackgroundTask(withName: name) { [weak self] in
            self?.finish(reason: "系统分配的后台时间到期")
        }
        #endif
    }

    func finish(reason: String = "任务结束") {
        #if !APP_EXTENSION
        lock.lock()
        let current = identifier
        identifier = .invalid
        lock.unlock()
        guard current != .invalid else { return }
        let remaining = UIApplication.shared.backgroundTimeRemaining
        MediaTrace.event("短时后台任务结束", detail: "\(reason)，剩余\(remaining.isFinite ? String(format: "%.0f秒", remaining) : "未知")")
        UIApplication.shared.endBackgroundTask(current)
        #endif
    }
}

enum MediaProcessingError: LocalizedError {
    case timeout(seconds: Int, stage: String)
    case transcodeFailed(stage: String, detail: String)

    var errorDescription: String? {
        switch self {
        case .timeout(let seconds, let stage):
            return "视频\(stage)超过 \(seconds) 秒无结果，已取消并保留本地文件，请重试"
        case .transcodeFailed(let stage, let detail):
            return "视频\(stage)失败：\(detail)"
        }
    }
}

/// 媒体处理看门狗：调用层到点立即把上传队列切到失败/兜底，不被不响应取消的系统编码线程永久挂住。
/// 注意：AVFoundation 若阻塞在系统 finishWriting，Task 取消只能发协作取消信号，不能强杀系统线程。
enum MediaProcessingWatchdog {
    private final class ResumeBox<T> {
        private let lock = NSLock()
        private var continuation: CheckedContinuation<T, Error>?
        private var finished = false

        init(_ continuation: CheckedContinuation<T, Error>) {
            self.continuation = continuation
        }

        func succeed(_ value: T) {
            take()?.resume(returning: value)
        }

        @discardableResult
        func fail(_ error: Error) -> Bool {
            guard let continuation = take() else { return false }
            continuation.resume(throwing: error)
            return true
        }

        private func take() -> CheckedContinuation<T, Error>? {
            lock.lock()
            defer { lock.unlock() }
            guard !finished else { return nil }
            finished = true
            let value = continuation
            continuation = nil
            return value
        }
    }

    static func run<T>(seconds: Int,
                       stage: String,
                       operation: @escaping () async -> T?) async throws -> T {
        let start = Date()
        let watchdogID = UUID().uuidString.prefix(8)
        return try await withCheckedThrowingContinuation { continuation in
            let box = ResumeBox<T>(continuation)

            let work = Task {
                let value = await operation()
                if let value {
                    box.succeed(value)
                } else if box.fail(MediaProcessingError.transcodeFailed(
                    stage: stage,
                    detail: "耗时\(MediaTrace.duration(start))，未生成可用文件")) {
                    MediaTrace.event(stage, result: "失败",
                                     detail: "[\(watchdogID)] 耗时\(MediaTrace.duration(start))，未生成可用文件")
                }
            }

            Task {
                try? await Task.sleep(nanoseconds: UInt64(seconds) * 1_000_000_000)
                guard !Task.isCancelled else { return }
                work.cancel()
                let error = MediaProcessingError.timeout(seconds: seconds, stage: stage)
                // 操作可能恰好在超时定时器恢复前完成；ResumeBox 已结束时不能再补打“超时取消”，
                // 否则后台睡眠导致定时器延迟触发，会给成功任务伪造一条 1188 秒后的失败日志。
                if box.fail(error) {
                    MediaTrace.event(stage, result: "超时/取消",
                                     detail: "[\(watchdogID)] 耗时\(MediaTrace.duration(start))，\(error.localizedDescription)")
                }
            }
        }
    }
}

// MARK: - v2.52 上传超时与看门狗


// MARK: - 视频处理产物缓存

/// 同一源文件、同一压缩参数的产物缓存。重试/补传不再重复编码，也避免每次编码 SHA 不同
/// 导致服务端生成一串 `-88d525b3` 冗余视频。缓存只放 Caches，系统可清理，丢失后重新编码即可。
enum MediaProcessedCache {
    private static let version = "v1-960-1m-h264-aac"
    private static var directory: URL {
        let base = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
        let dir = base.appendingPathComponent("house-media-processing", isDirectory: true)
        if !FileManager.default.fileExists(atPath: dir.path) {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir
    }

    static func fingerprint(fileURL: URL) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: fileURL) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        while true {
            let chunk = try? handle.read(upToCount: 1_048_576)
            guard let chunk, !chunk.isEmpty else { break }
            hasher.update(data: chunk)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    static func data(forSource url: URL, compress: Bool) -> Data? {
        guard let key = fingerprint(fileURL: url) else { return nil }
        let cacheURL = directory.appendingPathComponent("\(key)-\(compress ? "c" : "p")-\(version).mp4")
        guard let data = try? Data(contentsOf: cacheURL), !data.isEmpty else { return nil }
        MediaTrace.event("视频压缩缓存命中", detail: "\(data.count / 1_000_000)MB")
        return data
    }

    static func store(_ data: Data, source url: URL, compress: Bool) {
        guard !data.isEmpty, let key = fingerprint(fileURL: url) else { return }
        let cacheURL = directory.appendingPathComponent("\(key)-\(compress ? "c" : "p")-\(version).mp4")
        try? data.write(to: cacheURL, options: .atomic)
    }
}

// MARK: - 图片压缩 / 视频转码

enum MediaOptimizer {
    static func scaledJPEG(_ image: UIImage, target: CGSize, quality: CGFloat) -> Data? {
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1
        let renderer = UIGraphicsImageRenderer(size: target, format: format)
        return renderer.jpegData(withCompressionQuality: quality) { _ in
            image.draw(in: CGRect(origin: .zero, size: target))
        }
    }

    // MARK: - 视频转码入口

    static func compressedVideoData(from url: URL, onProgress: ((Double) -> Void)? = nil) async -> Data? {
        let startedAt = Date()
        MediaTrace.event("手动转码开始", detail: url.lastPathComponent)
        let asset = AVURLAsset(url: url)
        let temp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".mp4")
        defer { try? FileManager.default.removeItem(at: temp) }

        guard let videoTrack = (try? await asset.loadTracks(withMediaType: .video))?.first else {
            MediaTrace.event("手动转码失败", result: "失败", detail: "无法读取视频轨道，耗时\(MediaTrace.duration(startedAt))")
            return nil
        }
        let naturalSize = (try? await videoTrack.load(.naturalSize)) ?? CGSize(width: 1280, height: 720)
        let transform = (try? await videoTrack.load(.preferredTransform)) ?? .identity
        let duration = (try? await asset.load(.duration)) ?? CMTime(value: 1, timescale: 1)
        let durationSeconds = CMTimeGetSeconds(duration)
        let safeDuration = durationSeconds.isFinite && durationSeconds > 0 ? durationSeconds : 1
        let nominalFPS = (try? await videoTrack.load(.nominalFrameRate)) ?? 30
        // 用视频轨道自己的时间范围做进度基准；资产 duration 可能包含更长的音轨尾巴，
        // 直接拿 PTS / 资产时长会出现“永远停在 97%”的假进度。
        let videoTimeRange = (try? await videoTrack.load(.timeRange)) ?? CMTimeRange(start: .zero, duration: duration)
        let trackStart = CMTimeGetSeconds(videoTimeRange.start)
        let trackDuration = CMTimeGetSeconds(videoTimeRange.duration)
        let safeTrackDuration = trackDuration.isFinite && trackDuration > 0 ? trackDuration : safeDuration
        let safeTrackStart = trackStart.isFinite ? max(0, trackStart) : 0
        let fpsForProgress = nominalFPS > 1 ? nominalFPS : 30
        let oneFrame = 1.0 / Double(fpsForProgress)
        let audioTrack = (try? await asset.loadTracks(withMediaType: .audio))?.first

        let longSide = max(naturalSize.width, naturalSize.height)
        guard longSide > 0 else { return nil }
        let shrink = min(960.0 / Double(longSide), 1.0)
        var outW = Int((Double(naturalSize.width) * shrink).rounded())
        var outH = Int((Double(naturalSize.height) * shrink).rounded())
        outW -= outW % 2
        outH -= outH % 2
        outW = max(outW, 2)
        outH = max(outH, 2)

        // 码率按像素面积等比缩放：960×540 = 1.0 Mbps，更小的片子相应降低，下限 400 kbps
        let pixelRatio = min(Double(outW * outH) / Double(960 * 540), 1.0)
        let videoBitrate = max(Int(1_000_000 * pixelRatio), 400_000)
        let fps = nominalFPS > 1 ? max(Int(nominalFPS.rounded()), 15) : 30

        let videoSettings: [String: Any] = [
            AVVideoCodecKey: AVVideoCodecType.h264,
            AVVideoWidthKey: outW,
            AVVideoHeightKey: outH,
            AVVideoCompressionPropertiesKey: [
                AVVideoAverageBitRateKey: videoBitrate,
                AVVideoMaxKeyFrameIntervalKey: fps * 2,
                AVVideoProfileLevelKey: AVVideoProfileLevelH264HighAutoLevel,
                AVVideoExpectedSourceFrameRateKey: fps,
                AVVideoAllowFrameReorderingKey: true
            ] as [String: Any]
        ]

        guard let writer = try? AVAssetWriter(outputURL: temp, fileType: .mp4),
              let reader = try? AVAssetReader(asset: asset) else {
            MediaTrace.event("手动转码失败", result: "失败", detail: "无法创建 reader/writer，耗时\(MediaTrace.duration(startedAt))")
            return nil
        }
        // 上传的是临时 mp4，不需要为网络播放做 faststart 二次搬运。
        // 打开它会让 finishWriting 在 97% 后长时间静默重写 moov，任务看起来像卡死。
        writer.shouldOptimizeForNetworkUse = false

        let videoInput = AVAssetWriterInput(mediaType: .video, outputSettings: videoSettings)
        videoInput.expectsMediaDataInRealTime = false
        videoInput.transform = transform
        guard writer.canAdd(videoInput) else { return nil }
        writer.add(videoInput)

        let adaptor = AVAssetWriterInputPixelBufferAdaptor(
            assetWriterInput: videoInput,
            sourcePixelBufferAttributes: [
                kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
                kCVPixelBufferWidthKey as String: outW,
                kCVPixelBufferHeightKey as String: outH
            ] as [String: Any]
        )

        let videoOutput = AVAssetReaderTrackOutput(
            track: videoTrack,
            outputSettings: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        )
        videoOutput.alwaysCopiesSampleData = false
        guard reader.canAdd(videoOutput) else { return nil }
        reader.add(videoOutput)

        // 音频同样按样本参数重编码：解成 PCM → AAC 96 kbps
        var audioInput: AVAssetWriterInput?
        var audioOutput: AVAssetReaderTrackOutput?
        if let audioTrack {
            let pcmSettings: [String: Any] = [
                AVFormatIDKey: kAudioFormatLinearPCM,
                AVNumberOfChannelsKey: 2,
                AVSampleRateKey: 44100,
                AVLinearPCMBitDepthKey: 16,
                AVLinearPCMIsFloatKey: false,
                AVLinearPCMIsBigEndianKey: false,
                AVLinearPCMIsNonInterleaved: false
            ]
            let aacSettings: [String: Any] = [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVNumberOfChannelsKey: 2,
                AVSampleRateKey: 44100,
                AVEncoderBitRateKey: 96_000
            ]
            let out = AVAssetReaderTrackOutput(track: audioTrack, outputSettings: pcmSettings)
            out.alwaysCopiesSampleData = false
            let input = AVAssetWriterInput(mediaType: .audio, outputSettings: aacSettings)
            input.expectsMediaDataInRealTime = false
            if reader.canAdd(out), writer.canAdd(input) {
                reader.add(out)
                writer.add(input)
                audioOutput = out
                audioInput = input
            }
        }

        guard writer.startWriting(), reader.startReading() else {
            MediaTrace.event("手动转码失败", result: "失败",
                             detail: "startWriting/startReading 失败：writer=\(writer.error?.localizedDescription ?? "-") reader=\(reader.error?.localizedDescription ?? "-")")
            return nil
        }
        MediaTrace.event("手动转码编码中", detail: "\(outW)x\(outH)，约\(videoBitrate/1000)kbps")
        writer.startSession(atSourceTime: .zero)

        let ciContext = CIContext(options: [.cacheIntermediates: false])
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let outRect = CGRect(x: 0, y: 0, width: outW, height: outH)

        let cancelFlag = CancellationFlag()
        let finished: Bool = await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
            DispatchQueue(label: "media.video.compress").async {
                var ok = true
                var lastProgressAt = Date.distantPast
                var lastHeartbeatAt = Date.distantPast
                var lastHeartbeatPTS: Double = -1

                func drainAudio() {
                    guard let input = audioInput, let output = audioOutput else { return }
                    while input.isReadyForMoreMediaData, let sample = output.copyNextSampleBuffer() {
                        if !input.append(sample) {
                            ok = false
                            return
                        }
                    }
                }

                while ok {
                    if cancelFlag.isCancelled {
                        ok = false
                        break
                    }
                    if !videoInput.isReadyForMoreMediaData {
                        drainAudio()
                        Thread.sleep(forTimeInterval: 0.002)
                        continue
                    }
                    guard let sample = videoOutput.copyNextSampleBuffer() else { break }
                    // 按视频轨道时间轴推进：PTS 减去轨道起点，再补一帧时长，
                    // 这样最后一帧也能到 100%；不拿音轨更长的资产时长做分母。
                    // 每 100ms 最多回调一次，避免主线程被刷屏。
                    let pts = CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(sample))
                    let elapsed = (pts.isFinite ? pts : 0) - safeTrackStart + oneFrame
                    let fraction = min(max(elapsed / safeTrackDuration, 0), 0.99)
                    let now = Date()
                    if now.timeIntervalSince(lastProgressAt) >= 0.1 {
                        lastProgressAt = now
                        onProgress?(fraction)
                    }
                    if now.timeIntervalSince(lastHeartbeatAt) >= 5 {
                        let ptsText = pts.isFinite ? String(format: "%.2f", pts) : "nan"
                        MediaTrace.event(
                            "手动转码帧心跳",
                            detail: "PTS=\(ptsText)s，进度=\(Int(fraction * 100))%，" +
                                    "PTS推进=\(String(format: "%.2f", pts - lastHeartbeatPTS))s，" +
                                    "reader=\(reader.status.rawValue)，writer=\(writer.status.rawValue)，" +
                                    "videoReady=\(videoInput.isReadyForMoreMediaData)")
                        lastHeartbeatAt = now
                        lastHeartbeatPTS = pts
                    }
                    autoreleasepool {
                        guard let srcBuffer = CMSampleBufferGetImageBuffer(sample),
                              let pool = adaptor.pixelBufferPool else {
                            ok = false
                            return
                        }
                        var dstRef: CVPixelBuffer?
                        guard CVPixelBufferPoolCreatePixelBuffer(nil, pool, &dstRef) == kCVReturnSuccess,
                              let dst = dstRef else {
                            ok = false
                            return
                        }
                        let sourceImage = CIImage(cvPixelBuffer: srcBuffer)
                        let scaleX = CGFloat(outW) / CGFloat(CVPixelBufferGetWidth(srcBuffer))
                        let scaleY = CGFloat(outH) / CGFloat(CVPixelBufferGetHeight(srcBuffer))
                        let scaled = sourceImage.transformed(by: CGAffineTransform(scaleX: scaleX, y: scaleY))
                        ciContext.render(scaled, to: dst, bounds: outRect, colorSpace: colorSpace)
                        if !adaptor.append(dst, withPresentationTime: CMSampleBufferGetPresentationTimeStamp(sample)) {
                            ok = false
                        }
                    }
                    drainAudio()
                }

                videoInput.markAsFinished()
                audioInput?.markAsFinished()
                if ok, writer.status == .writing {
                    // 帧已经全部读完；AVAssetWriter 的 finishWriting 没有进度回调。
                    // 用负值明确告诉 UI 进入“收尾中”不确定阶段，不能继续假装 97% 在走。
                    MediaTrace.event("手动转码封装收尾", detail: "帧读取完成，等待 finishWriting")
                    onProgress?(-1)
                    let assetEnd = CMTimeGetSeconds(duration)
                    let endTime = CMTime(seconds: max(safeTrackStart + safeTrackDuration,
                                                       assetEnd.isFinite ? assetEnd : 0),
                                         preferredTimescale: 600)
                    writer.endSession(atSourceTime: endTime)
                    writer.finishWriting {
                        let completed = writer.status == .completed
                        if completed {
                            MediaTrace.event("手动转码完成", result: "成功",
                                             detail: "总耗时\(MediaTrace.duration(startedAt))")
                            onProgress?(1.0)
                        } else {
                            MediaTrace.event("手动转码收尾失败", result: "失败",
                                             detail: writer.error?.localizedDescription ?? "status=\(writer.status.rawValue)")
                        }
                        cont.resume(returning: completed)
                    }
                } else {
                    MediaTrace.event("手动转码编码中断", result: "失败",
                                     detail: "ok=\(ok), writer=\(writer.error?.localizedDescription ?? "-"), reader=\(reader.error?.localizedDescription ?? "-")")
                    writer.cancelWriting()
                    reader.cancelReading()
                    cont.resume(returning: false)
                }
            }
            }
        } onCancel: {
            cancelFlag.cancel()
        }
        guard finished, let data = try? Data(contentsOf: temp) else {
            MediaTrace.event("手动转码结果读取失败", result: "失败",
                             detail: "finished=\(finished)，耗时\(MediaTrace.duration(startedAt))")
            return nil
        }
        MediaTrace.event("手动转码结果可用", result: "成功",
                         detail: "\(data.count / 1_000_000)MB，耗时\(MediaTrace.duration(startedAt))")
        return data
    }

    static func uploadVideoData(from url: URL, compress: Bool, onProgress: ((Double) -> Void)? = nil) async -> Data? {
        let startedAt = Date()
        if !compress, url.pathExtension.lowercased() == "mp4" {
            MediaTrace.event("视频跳过处理", detail: "压缩关闭且已是 mp4，直接上传原文件")
            onProgress?(1.0)
            return try? Data(contentsOf: url)
        }
        if compress {
            MediaTrace.event("视频压缩入口", detail: "压缩开关开启，先手动编码")
            if let data = await compressedVideoData(from: url, onProgress: onProgress) {
                MediaTrace.event("视频压缩收口", result: "成功", detail: "手动编码，总耗时\(MediaTrace.duration(startedAt))")
                return data
            }
            if Task.isCancelled {
                MediaTrace.event("视频压缩收口", result: "取消", detail: "手动编码后任务已取消")
                return nil
            }
            MediaTrace.event("视频压缩降级", result: "进行中", detail: "改用系统 720P 导出")
            if let data = await exportedCompressedVideoData(from: url, onProgress: onProgress) {
                MediaTrace.event("视频压缩收口", result: "成功", detail: "系统720P导出，总耗时\(MediaTrace.duration(startedAt))")
                return data
            }
            if Task.isCancelled { return nil }
            MediaTrace.event("视频压缩降级", result: "进行中", detail: "系统压缩失败，仅尝试 MP4 兼容封装")
            let data = await mp4ContainerData(from: url, onProgress: onProgress)
            if data == nil {
                MediaTrace.event("视频压缩收口", result: "失败", detail: "所有转码/封装均失败，耗时\(MediaTrace.duration(startedAt))")
            }
            return data
        }
        MediaTrace.event("视频封装入口", detail: "压缩关闭，仅做 MP4 兼容封装")
        let data = await mp4ContainerData(from: url, onProgress: onProgress)
        if data == nil {
            MediaTrace.event("视频封装收口", result: "失败", detail: "耗时\(MediaTrace.duration(startedAt))")
        }
        return data
    }

    /// v2.60 兜底：手动 AVAssetReader/Writer 对部分 HEVC/可变帧率素材不稳时，回到旧版系统导出预设。
    /// 系统导出会完成容器重封装与兼容性转码，宁可体积略大，也不能让视频必然上传失败。
    static func exportedCompressedVideoData(from url: URL, onProgress: ((Double) -> Void)? = nil) async -> Data? {
        let asset = AVURLAsset(url: url)
        guard let export = AVAssetExportSession(asset: asset, presetName: AVAssetExportPreset1280x720) else { return nil }
        let temp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".mp4")
        defer { try? FileManager.default.removeItem(at: temp) }
        export.outputURL = temp
        export.outputFileType = .mp4
        export.shouldOptimizeForNetworkUse = false
        await runExportWithProgress(export, from: 0, to: 1, onProgress: onProgress)
        guard export.status == .completed, let data = try? Data(contentsOf: temp) else { return nil }
        return data
    }

    /// 原质量转 mp4 封装：先 passthrough（不重编码，mov→mp4 秒级，画质零损失），
    /// 不适用时回退 AVAssetExportPresetHighestQuality 原质量重编码。全失败返回 nil，调用方保留原文件。
    static func mp4ContainerData(from url: URL, onProgress: ((Double) -> Void)? = nil) async -> Data? {
        let asset = AVURLAsset(url: url)
        let temp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".mp4")
        defer { try? FileManager.default.removeItem(at: temp) }

        if let export = AVAssetExportSession(asset: asset, presetName: AVAssetExportPresetPassthrough) {
            export.outputURL = temp
            export.outputFileType = .mp4
            await runExportWithProgress(export, from: 0, to: 0.5, onProgress: onProgress)
            if export.status == .completed, let data = try? Data(contentsOf: temp) {
                onProgress?(1.0)
                return data
            }
            if Task.isCancelled { return nil }
        }

        if let export = AVAssetExportSession(asset: asset, presetName: AVAssetExportPresetHighestQuality) {
            export.outputURL = temp
            export.outputFileType = .mp4
            export.shouldOptimizeForNetworkUse = false
            await runExportWithProgress(export, from: 0.5, to: 1.0, onProgress: onProgress)
            if export.status == .completed, let data = try? Data(contentsOf: temp) {
                return data
            }
        }
        return nil
    }

    /// v2.60：AVAssetExportSession 没有逐帧回调，用 100ms 轮询 progress 把转码百分比送给卡片；
    /// `from/to` 用于 passthrough → 原质量重编码的两次尝试，避免回退时进度归零。
    static func runExportWithProgress(_ export: AVAssetExportSession,
                                              from start: Double,
                                              to end: Double,
                                              onProgress: ((Double) -> Void)?) async {
        let poll = Task {
            while !Task.isCancelled {
                let status = export.status
                guard status == .exporting || status == .waiting else { break }
                let p = min(max(Double(export.progress), 0), 0.99)
                onProgress?(start + (end - start) * p)
                try? await Task.sleep(nanoseconds: 100_000_000)
            }
        }
        await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                export.exportAsynchronously { cont.resume() }
            }
        } onCancel: {
            export.cancelExport()
        }
        poll.cancel()
        if export.status == .completed {
            onProgress?(end)
        }
    }

    static func optimizedImageDataForUpload(_ data: Data, compress: Bool) -> Data? {
        guard let image = UIImage(data: data) else { return nil }
        let w = image.size.width
        let h = image.size.height
        guard w > 0, h > 0 else { return nil }
        if !compress {
            return image.jpegData(compressionQuality: 0.85)
        }
        let maxSide: CGFloat = 1600
        let scale = min(maxSide / max(w, h), 1)
        if scale >= 1 {
            return image.jpegData(compressionQuality: 0.8)
        }
        let target = CGSize(width: max(Int(w * scale), 1), height: max(Int(h * scale), 1))
        return scaledJPEG(image, target: target, quality: 0.8)
    }

    /// 视频：统一转 mp4（H.264/AAC）。
    /// 压缩开关开 → 长边 960 / 约 1 Mbps；关 → 原质量转封装，画质不损失。
    static func optimizedVideoDataForUpload(from url: URL, compress: Bool,
                                            onProgress: ((Double) -> Void)? = nil) async -> Data? {
        if let cached = MediaProcessedCache.data(forSource: url, compress: compress) {
            onProgress?(1.0)
            return cached
        }
        let data = await uploadVideoData(from: url, compress: compress, onProgress: onProgress)
        if let data { MediaProcessedCache.store(data, source: url, compress: compress) }
        return data
    }

    /// 内存里的视频数据（旧版本已落盘的 .mov 补传路径）先落临时文件，再走同一套转码。
    static func optimizedVideoDataForUpload(from data: Data, compress: Bool,
                                            onProgress: ((Double) -> Void)? = nil) async -> Data? {
        let temp = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString + ".mov")
        defer { try? FileManager.default.removeItem(at: temp) }
        guard (try? data.write(to: temp)) != nil else { return nil }
        return await optimizedVideoDataForUpload(from: temp, compress: compress,
                                                 onProgress: onProgress)
    }
}
