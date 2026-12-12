using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

/// <summary>
/// 服务器版新增/覆盖房源。与旧 COS 版保持相同的 UI 行为：
/// 新增前查重、媒体部分成功可待重试、重复房源可提取旧媒体后覆盖上传。
/// 区别是房源与媒体都写 /api/house，服务器自己维护 revision、账本和总清单。
/// </summary>
public sealed class ServerHouseUploadService : IDisposable
{
    private readonly AppSettings _settings;
    private readonly ServerHouseClient _client;
    private readonly MediaProcessor _media;

    public ServerHouseUploadService(AppSettings settings)
    {
        _settings = settings.Copy();
        _client = new ServerHouseClient(_settings);
        var ffmpeg = new FfmpegService();
        _media = new MediaProcessor(_settings, new ImageCompressor(ffmpeg), ffmpeg);
    }

    public static int ParsePrice(string text) =>
        int.TryParse((text ?? "").Trim(), out var value) ? value : 0;

    public static string NormalizeStatus(string? status) =>
        status == "rented" ? "rented" : "available";

    public async Task<UploadResult> UploadAsync(
        UploadRequest request,
        IProgress<UploadProgress> progress,
        CancellationToken ct = default)
    {
        var room = RoomKeyParser.Parse(request.RoomInput);
        var price = ParsePrice(request.PriceText);
        var status = NormalizeStatus(request.Status);
        var images = request.Media.Count(m => m.Kind == MediaKind.Image);
        var videos = request.Media.Count(m => m.Kind == MediaKind.Video);
        if (request.Media.Count > 50)
            throw new UploadException("一次最多上传 50 个媒体，请分批添加");

        progress.Report(new UploadProgress { Percent = 1, Stage = "检查服务器房源", Detail = room.RoomKey });
        var existing = request.ReplaceExisting
            ? await TryGetDuplicateAsync(room.RoomKey, ct)
            : null;
        if (!request.ReplaceExisting)
            await EnsureNotDuplicateAsync(room.RoomKey, ct);

        var stageDir = _media.CreateStageDirectory();
        var prepared = new List<PreparedMedia>();
        var uploaded = new List<ServerMediaRef>();
        try
        {
            prepared = await _media.PrepareAllAsync(
                request, room, stageDir,
                (p, stage, detail) => progress.Report(new UploadProgress
                    { Percent = p, Stage = stage, Detail = detail }),
                ct);

            foreach (var item in prepared)
            {
                item.UploadName = item.Source.Kind == MediaKind.Video
                    ? MediaNaming.CloudVideoName(item.MediaName)
                    : item.MediaName;
                item.CloudKey = ServerObjectKey(room.RoomKey, item.UploadName);
            }

            progress.Report(new UploadProgress
                { Percent = 35, Stage = "检查服务器房号占用", Detail = room.RoomKey });
            if (!request.ReplaceExisting) await EnsureNotDuplicateAsync(room.RoomKey, ct);

            var uploadable = prepared.Where(m => m.Prepared).ToList();
            for (var i = 0; i < uploadable.Count; i++)
            {
                ct.ThrowIfCancellationRequested();
                var item = uploadable[i];
                var basePercent = 35.0 + 50.0 * i / Math.Max(1, uploadable.Count);
                try
                {
                    progress.Report(new UploadProgress
                    {
                        Percent = basePercent,
                        Stage = "正在上传媒体",
                        Detail = $"{i + 1}/{uploadable.Count} · {item.UploadName}"
                    });
                    var reference = await _client.UploadMediaAsync(
                        room.RoomKey, item.StagedPath, item.UploadName,
                        item.Source.Kind == MediaKind.Video ? "video" : "image",
                        existing?.HouseUid ?? "",
                        (sent, length) =>
                        {
                            var p = length <= 0 ? 0 : (double)sent / length;
                            progress.Report(new UploadProgress
                            {
                                Percent = basePercent + 50.0 / Math.Max(1, uploadable.Count) * p,
                                Stage = "正在上传媒体",
                                Detail = $"{i + 1}/{uploadable.Count} · {Math.Round(p * 100)}%"
                            });
                        }, ct);
                    item.UploadError = null;
                    uploaded.Add(reference);
                }
                catch (OperationCanceledException) { throw; }
                catch (Exception ex)
                {
                    item.UploadError = NormalizeMediaError(ex);
                    LogService.Error("媒体上传失败：" + item.UploadName, ex);
                }
            }

            var successful = prepared.Where(m => m.Uploaded).ToList();
            var failed = prepared.Where(m => !m.Uploaded).ToList();
            var successfulRefs = uploaded
                .GroupBy(x => x.ObjectKey, StringComparer.Ordinal)
                .Select(g => g.First())
                .ToList();

            var removedNames = new HashSet<string>(
                request.RemoveMediaNames ?? new List<string>(), StringComparer.Ordinal);
            var baseMedia = existing?.ServerMedia.Select(m => m.ObjectKey).ToList() ?? new List<string>();
            var removedRefs = existing?.ServerMedia
                .Where(m => removedNames.Contains(m.FileName))
                .ToList() ?? new List<ServerMediaRef>();

            var desired = new List<ServerMediaRef>();
            var seen = new HashSet<string>(StringComparer.Ordinal);
            if (existing != null)
            {
                foreach (var media in existing.ServerMedia)
                {
                    if (removedNames.Contains(media.FileName)) continue;
                    if (seen.Add(media.ObjectKey)) desired.Add(media);
                }
            }
            foreach (var media in successfulRefs)
                if (seen.Add(media.ObjectKey)) desired.Add(media);

            progress.Report(new UploadProgress
                { Percent = 87, Stage = "写入服务器房源", Detail = room.RoomKey });
            var record = await _client.UpsertHouseAsync(
                room.RoomKey, room.RoomNo, room.Tower,
                (request.Landlord ?? "").Trim(), (request.Layout ?? "").Trim(),
                price, (request.Password ?? "").Trim(), (request.Remark ?? "").Trim(),
                status, desired,
                createOnly: existing == null,
                expectedRevision: existing?.Revision,
                baseMedia: existing == null ? null : baseMedia,
                removedMedia: removedRefs.Select(m => m.ObjectKey).ToList(),
                houseUid: existing?.HouseUid,
                ct);

            // v1.2：PC 上传也必须出现在服务器操作日志里；失败只记本机，不影响房源已保存。
            await AppendUploadOpAsync(
                room.RoomKey,
                existing == null ? "新增房源" : "更新房源",
                failed.Count == 0 ? "成功" : "部分失败",
                "图片 " + images + " 个、视频 " + videos + " 个"
                    + (failed.Count > 0 ? "；" + failed.Count + " 个媒体待重试" : ""),
                ct);

            // 去重命中时，新上传的媒体可能复用被标记移除的旧 objectKey；
            // 这种文件仍在 desired 引用里，不能按「旧媒体」把磁盘文件删掉。
            var keepKeys = new HashSet<string>(desired.Select(m => m.ObjectKey), StringComparer.Ordinal);
            foreach (var media in removedRefs)
            {
                if (keepKeys.Contains(media.ObjectKey)) continue;
                try { await _client.DeleteMediaAsync(room.RoomKey, media.FileName, ct); }
                catch (Exception ex) { LogService.Warn("旧媒体删除失败（" + media.FileName + "）：" + ex.Message); }
            }

            if (failed.Count > 0)
            {
                SavePendingMedia(room, record, successful, failed, stageDir);
                DeleteSuccessfulStageFiles(successful);
                var firstFailure = failed.FirstOrDefault()?.PrepareError
                                   ?? failed.FirstOrDefault()?.UploadError;
                var detail = HouseMediaLogFormat.FailureDetail(images, videos, firstFailure ?? "媒体上传失败");
                progress.Report(new UploadProgress
                    { Percent = 100, Stage = "房源已保存（部分媒体待重试）", Detail = detail });
                return new UploadResult
                {
                    Success = true,
                    RoomKey = room.RoomKey,
                    ImageCount = images,
                    VideoCount = videos,
                    FailedMediaCount = failed.Count,
                    ManifestWritten = true,
                    LogWritten = true,
                    HasPendingRetry = true,
                    Message = $"{room.RoomKey} 已写入服务器，{failed.Count} 个媒体未上传成功",
                    Warning = "已加入本机待重试媒体；可在顶部提示条点「重试」补传"
                };
            }

            progress.Report(new UploadProgress { Percent = 100, Stage = "上传完成", Detail = room.RoomKey });
            CleanupStageDirectory(stageDir);
            return new UploadResult
            {
                Success = true,
                RoomKey = room.RoomKey,
                ImageCount = images,
                VideoCount = videos,
                FailedMediaCount = 0,
                ManifestWritten = true,
                LogWritten = true,
                HasPendingRetry = false,
                Message = $"{room.RoomKey} 已同步到服务器"
            };
        }
        catch (DuplicateRoomException)
        {
            await CleanupUploadedAsync(room.RoomKey, uploaded);
            CleanupStageDirectory(stageDir);
            throw;
        }
        catch (OperationCanceledException)
        {
            await CleanupUploadedAsync(room.RoomKey, uploaded);
            CleanupStageDirectory(stageDir);
            throw;
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            await CleanupUploadedAsync(room.RoomKey, uploaded);
            CleanupStageDirectory(stageDir);
            LogService.Error((request.ReplaceExisting ? "更新房源失败：" : "新增房源失败：") + room.RoomKey, ex);
            throw new UploadException(CleanupMessage(ex));
        }
    }

    public async Task<UploadResult> RetryPendingAsync(
        PendingMediaJob job,
        IProgress<UploadProgress> progress,
        CancellationToken ct = default)
    {
        var current = await _client.GetHouseAsync(job.RoomKey, ct)
                      ?? throw new UploadException("服务器房源已不存在，无法补传媒体：" + job.RoomKey);
        var room = new ParsedRoom(job.RoomNo, job.Tower, job.RoomKey, false);
        var stageDir = _media.CreateStageDirectory();
        var retried = new List<ServerMediaRef>();
        var retriedPrepared = new List<PreparedMedia>();
        var remaining = new List<PendingMediaItem>();
        var index = 0;
        var total = Math.Max(1, job.FailedMedia.Count);

        foreach (var item in job.FailedMedia)
        {
            ct.ThrowIfCancellationRequested();
            var source = new MediaSource
            {
                SourcePath = item.SourcePath,
                FileName = Path.GetFileName(item.SourcePath),
                Kind = item.Kind,
                Size = item.Size
            };
            PreparedMedia prepared;
            if (!string.IsNullOrWhiteSpace(item.StagedPath) && File.Exists(item.StagedPath)
                && new FileInfo(item.StagedPath).Length > 0)
            {
                prepared = new PreparedMedia
                {
                    Source = source,
                    MediaName = item.MediaName,
                    UploadName = item.Kind == MediaKind.Video
                        ? MediaNaming.CloudVideoName(item.MediaName)
                        : item.MediaName,
                    StagedPath = item.StagedPath,
                    CloudKey = ServerObjectKey(job.RoomKey, item.Kind == MediaKind.Video ? MediaNaming.CloudVideoName(item.MediaName) : item.MediaName),
                    ContentType = item.ContentType,
                    Size = new FileInfo(item.StagedPath).Length
                };
            }
            else
            {
                prepared = await _media.PrepareOneAsync(
                    source, room, stageDir, item.MediaName, _settings.CompressMedia,
                    (p, stage, detail) => progress.Report(new UploadProgress
                    {
                        Percent = 40.0 * index / total + 30.0 * p / total,
                        Stage = stage,
                        Detail = detail
                    }), ct);
                prepared.UploadName = prepared.Source.Kind == MediaKind.Video
                    ? MediaNaming.CloudVideoName(prepared.MediaName)
                    : prepared.MediaName;
                prepared.CloudKey = ServerObjectKey(job.RoomKey, prepared.UploadName);
            }

            if (prepared.Prepared)
            {
                try
                {
                    progress.Report(new UploadProgress
                    {
                        Percent = 40.0 * (index + 1) / total,
                        Stage = "正在补传媒体",
                        Detail = prepared.UploadName
                    });
                    retried.Add(await _client.UploadMediaAsync(
                        job.RoomKey, prepared.StagedPath, prepared.UploadName,
                        prepared.Source.Kind == MediaKind.Video ? "video" : "image",
                        current.HouseUid, null, ct));
                    retriedPrepared.Add(prepared);
                }
                catch (Exception ex)
                {
                    prepared.UploadError = ex.Message;
                }
            }

            if (!prepared.Uploaded)
            {
                remaining.Add(new PendingMediaItem
                {
                    SourcePath = item.SourcePath,
                    MediaName = item.MediaName,
                    StagedPath = prepared.Prepared ? prepared.StagedPath : item.StagedPath,
                    CloudKey = prepared.CloudKey,
                    ContentType = item.ContentType,
                    Size = prepared.Size > 0 ? prepared.Size : item.Size,
                    Kind = item.Kind
                });
            }
            index++;
        }

        if (retried.Count > 0)
        {
            progress.Report(new UploadProgress { Percent = 72, Stage = "更新服务器房源", Detail = job.RoomKey });
            var desired = current.ServerMedia.ToList();
            var seen = new HashSet<string>(desired.Select(m => m.ObjectKey), StringComparer.Ordinal);
            foreach (var media in retried)
                if (seen.Add(media.ObjectKey)) desired.Add(media);
            await _client.UpsertHouseAsync(
                current.RoomKey, current.RoomNo, current.Tower,
                current.Landlord, current.Layout, current.Price,
                current.Password, current.Remark, current.Status,
                desired, createOnly: false, expectedRevision: current.Revision,
                baseMedia: current.ServerMedia.Select(m => m.ObjectKey).ToList(),
                removedMedia: null, houseUid: current.HouseUid, ct);
            // v1.2：补传媒体同样记一条服务器操作日志，PC 的每次成功写入都能追溯。
            await AppendUploadOpAsync(
                current.RoomKey, "补传媒体",
                remaining.Count == 0 ? "成功" : "部分失败",
                HouseMediaLogFormat.RetryDetail(retried.Count, remaining.Count == 0), ct);
        }

        var allDone = remaining.Count == 0;
        if (allDone)
        {
            PendingMediaStore.Remove(job.RoomKey);
            var detail = HouseMediaLogFormat.RetryDetail(retried.Count, true);
            progress.Report(new UploadProgress { Percent = 100, Stage = "补传完成", Detail = detail });
            DeleteSuccessfulStageFiles(retriedPrepared);
            CleanupStageDirectory(stageDir);
            return new UploadResult
            {
                Success = true,
                RoomKey = job.RoomKey,
                FailedMediaCount = 0,
                ManifestWritten = true,
                LogWritten = true,
                HasPendingRetry = false,
                Message = detail
            };
        }

        job.FailedMedia = remaining;
        var existing = job.ExistingMediaNames.ToList();
        foreach (var item in retried)
            if (!existing.Contains(item.FileName)) existing.Add(item.FileName);
        job.ExistingMediaNames = existing;
        PendingMediaStore.Upsert(job);
        DeleteSuccessfulStageFiles(retriedPrepared);
        // 还有失败媒体：保留 stage 目录，供下次直接重试暂存文件。
        return new UploadResult
        {
            Success = false,
            RoomKey = job.RoomKey,
            FailedMediaCount = remaining.Count,
            ManifestWritten = true,
            LogWritten = true,
            HasPendingRetry = true,
            Message = $"{job.RoomKey} 还有 {remaining.Count} 个媒体未补传成功",
            Warning = "可稍后再次点重试"
        };
    }

    public async Task<CloudHouseRecord?> TryGetDuplicateAsync(string roomKey, CancellationToken ct = default) =>
        await _client.GetHouseAsync(roomKey, ct);

    private async Task EnsureNotDuplicateAsync(string roomKey, CancellationToken ct)
    {
        var existing = await _client.GetHouseAsync(roomKey, ct);
        if (existing != null) throw new DuplicateRoomException(existing);
    }

    private void SavePendingMedia(
        ParsedRoom room,
        CloudHouseRecord record,
        IReadOnlyList<PreparedMedia> successful,
        IReadOnlyList<PreparedMedia> failed,
        string stageDir)
    {
        var job = new PendingMediaJob
        {
            RoomKey = room.RoomKey,
            RoomNo = room.RoomNo,
            Tower = room.Tower,
            Landlord = record.Landlord,
            Layout = record.Layout,
            Price = record.Price,
            Password = record.Password,
            Remark = record.Remark,
            Status = record.Status,
            Revision = record.Revision,
            ExistingMediaNames = record.ServerMedia.Select(m => m.FileName).ToList(),
            FailedMedia = failed.Select(m => new PendingMediaItem
            {
                SourcePath = m.Source.SourcePath,
                MediaName = m.MediaName,
                StagedPath = m.StagedPath,
                CloudKey = m.CloudKey,
                ContentType = m.ContentType,
                Size = m.Size,
                Kind = m.Source.Kind
            }).ToList(),
            CreatedAt = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss")
        };
        PendingMediaStore.Upsert(job);
    }

    private async Task AppendUploadOpAsync(string roomKey, string action, string result,
                                           string detail, CancellationToken ct)
    {
        try
        {
            await _client.AppendOpsAsync("房源", action, result, detail, roomKey, ct);
        }
        catch (Exception ex)
        {
            // 房源已经保存成功，操作日志失败只留本机记录，不能让用户重传一遍。
            LogService.Warn("服务器操作日志写入失败（" + roomKey + "）：" + ex.Message);
        }
    }

    private async Task CleanupUploadedAsync(string roomKey, IEnumerable<ServerMediaRef> uploaded)
    {
        foreach (var media in uploaded.Where(m => !m.Deduplicated))
        {
            try { await _client.DeleteMediaAsync(roomKey, media.FileName); }
            catch { /* 孤儿媒体由服务器清理入口兜底 */ }
        }
    }

    private static string ServerObjectKey(string roomKey, string fileName) =>
        $"houses/{roomKey}/{fileName}";

    private static void DeleteSuccessfulStageFiles(IEnumerable<PreparedMedia> media)
    {
        foreach (var item in media)
        {
            try { if (item.StagedPath != null && File.Exists(item.StagedPath)) File.Delete(item.StagedPath); }
            catch { }
        }
    }

    private static void DeleteStageFiles(IEnumerable<PreparedMedia> media) => DeleteSuccessfulStageFiles(media);

    private static void CleanupStageDirectory(string dir)
    {
        try { if (Directory.Exists(dir)) Directory.Delete(dir, true); }
        catch { }
    }

    private static string CleanupMessage(Exception ex)
    {
        if (ex is UploadException or DuplicateRoomException) return ex.Message;
        if (ex is HttpRequestException http)
            return "网络不可用：" + http.Message;
        if (ex is TaskCanceledException)
            return "请求超时，请检查服务器地址与网络";
        return ex.Message.Length == 0 ? "上传失败" : ex.Message;
    }

    private static string NormalizeMediaError(Exception ex)
    {
        if (ex is OperationCanceledException) return "已取消上传";
        if (ex is FileNotFoundException or DirectoryNotFoundException) return "本地文件不存在：" + ex.Message;
        if (ex is FfmpegException ff) return ff.Message;
        if (ex is ImageException im) return im.Message;
        if (ex is UploadException up) return up.Message;
        if (ex is HttpRequestException) return "网络不可用：" + ex.Message;
        return ex.Message.Length == 0 ? "媒体上传失败" : ex.Message;
    }

    public void Dispose() => _client.Dispose();
}
