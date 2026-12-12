using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

public sealed class MediaProcessor
{
    private readonly AppSettings _settings;
    private readonly ImageCompressor _images;
    private readonly FfmpegService _ffmpeg;

    public MediaProcessor(AppSettings settings, ImageCompressor images, FfmpegService ffmpeg)
    {
        _settings = settings;
        _images = images;
        _ffmpeg = ffmpeg;
    }

    public string CreateStageDirectory()
    {
        AppPaths.EnsureDirectories();
        var dir = Path.Combine(AppPaths.StageRoot, DateTime.Now.ToString("yyyyMMdd-HHmmss") + "-" + MediaNaming.NewId());
        Directory.CreateDirectory(dir);
        return dir;
    }

    public async Task<List<PreparedMedia>> PrepareAllAsync(
        UploadRequest request,
        ParsedRoom room,
        string stageDir,
        Action<double, string, string> onProgress,
        CancellationToken ct = default)
    {
        var result = new List<PreparedMedia>();
        var total = Math.Max(1, request.Media.Count);

        for (var i = 0; i < request.Media.Count; i++)
        {
            ct.ThrowIfCancellationRequested();
            var source = request.Media[i];
            var basePercent = 35.0 * i / total;

            var id = MediaNaming.NewId();
            if (source.Kind == MediaKind.Image)
            {
                var name = MediaNaming.ImageName(room.RoomKey, id);
                var staged = Path.Combine(stageDir, name);
                var prepared = new PreparedMedia
                {
                    Source = source,
                    MediaName = name,
                    StagedPath = staged,
                    CloudKey = MediaNaming.CloudKey(room.RoomKey, name),
                    ContentType = "image/jpeg"
                };

                onProgress(basePercent, "正在处理图片", $"{i + 1}/{request.Media.Count} · {source.FileName}");
                try
                {
                    var info = await _images.PrepareAsync(source.SourcePath, staged, request.Compress, ct);
                    prepared.Size = info.Bytes;
                    onProgress(basePercent + 35.0 / total, "图片已就绪", $"{i + 1}/{request.Media.Count} · {source.FileName}");
                }
                catch (OperationCanceledException) { throw; }
                catch (Exception ex)
                {
                    prepared.PrepareError = NormalizeMediaError(ex);
                    LogService.Error("图片处理失败：" + source.SourcePath, ex);
                }

                result.Add(prepared);
                continue;
            }

            var ext = MediaNaming.CleanExtension(Path.GetExtension(source.FileName), "mov");
            var videoName = MediaNaming.VideoName(room.RoomKey, ext, id);
            var mp4Path = Path.Combine(stageDir, Path.GetFileNameWithoutExtension(videoName) + ".mp4");
            var video = new PreparedMedia
            {
                Source = source,
                MediaName = videoName,
                StagedPath = mp4Path,
                CloudKey = MediaNaming.CloudVideoKey(room.RoomKey, videoName),
                ContentType = "video/mp4"
            };

            try
            {
                onProgress(basePercent, "正在读取视频", $"{i + 1}/{request.Media.Count} · {source.FileName}");
                var probe = await _ffmpeg.ProbeAsync(source.SourcePath, ct);
                await _ffmpeg.TranscodeAsync(
                    source.SourcePath, mp4Path, probe,
                    p => onProgress(basePercent + 30.0 / total * p, "正在转码视频", $"{Math.Round(p * 100)}% · {source.FileName}"),
                    ct);

                video.Size = new FileInfo(mp4Path).Length;

                onProgress(basePercent + 35.0 / total, "视频已就绪", $"{i + 1}/{request.Media.Count} · {source.FileName}");
            }
            catch (OperationCanceledException) { throw; }
            catch (Exception ex)
            {
                video.PrepareError = NormalizeMediaError(ex);
                LogService.Error("视频处理失败：" + source.SourcePath, ex);
            }

            result.Add(video);
        }

        return result;
    }

    public async Task<PreparedMedia> PrepareOneAsync(
        MediaSource source,
        ParsedRoom room,
        string stageDir,
        string mediaName,
        bool compress,
        Action<double, string, string> onProgress,
        CancellationToken ct = default)
    {
        if (source.Kind == MediaKind.Image)
        {
            var staged = Path.Combine(stageDir, mediaName);
            var item = new PreparedMedia
            {
                Source = source,
                MediaName = mediaName,
                StagedPath = staged,
                CloudKey = MediaNaming.CloudKey(room.RoomKey, mediaName),
                ContentType = "image/jpeg"
            };
            try
            {
                onProgress(0, "正在处理图片", source.FileName);
                var info = await _images.PrepareAsync(source.SourcePath, staged, compress, ct);
                item.Size = info.Bytes;
                onProgress(1, "图片已就绪", source.FileName);
            }
            catch (OperationCanceledException) { throw; }
            catch (Exception ex)
            {
                item.PrepareError = NormalizeMediaError(ex);
            }
            return item;
        }

        var mp4Name = Path.GetFileNameWithoutExtension(mediaName) + ".mp4";
        var mp4Path = Path.Combine(stageDir, mp4Name);
        var video = new PreparedMedia
        {
            Source = source,
            MediaName = mediaName,
            StagedPath = mp4Path,
            CloudKey = MediaNaming.CloudVideoKey(room.RoomKey, mediaName),
            ContentType = "video/mp4"
        };
        try
        {
            onProgress(0, "正在读取视频", source.FileName);
            var probe = await _ffmpeg.ProbeAsync(source.SourcePath, ct);
            await _ffmpeg.TranscodeAsync(source.SourcePath, mp4Path, probe,
                p => onProgress(p, "正在转码视频", Math.Round(p * 100) + "%"), ct);
            video.Size = new FileInfo(mp4Path).Length;

        }
        catch (OperationCanceledException) { throw; }
        catch (Exception ex)
        {
            video.PrepareError = NormalizeMediaError(ex);
        }
        return video;
    }

    public static void CopySourceToStage(MediaSource source, string stageDir, out string stagedPath, out string mediaName)
    {
        var ext = MediaNaming.CleanExtension(Path.GetExtension(source.FileName), "mov");
        mediaName = MediaNaming.VideoName("tmp", ext, MediaNaming.NewId());
        stagedPath = Path.Combine(stageDir, mediaName);
        File.Copy(source.SourcePath, stagedPath, true);
    }

    private static string NormalizeMediaError(Exception ex)
    {
        if (ex is OperationCanceledException) return "已取消上传";
        if (ex is FileNotFoundException or DirectoryNotFoundException) return "本地文件不存在：" + ex.Message;
        if (ex is FfmpegException ff) return ff.Message;
        if (ex is ImageException im) return im.Message;
        return ex.Message.Length == 0 ? "媒体上传失败" : ex.Message;
    }
}
