using System.Diagnostics;
using System.Globalization;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace GongyuPcUploader.Services;

public sealed class FfmpegException : Exception
{
    public FfmpegException(string message) : base(message) { }
}

public sealed record VideoProbe(
    int Width,
    int Height,
    int DisplayWidth,
    int DisplayHeight,
    double DurationSeconds,
    double Fps,
    int Rotation,
    bool HasAudio);

public sealed class FfmpegService
{
    private readonly string _ffmpegPath;

    public FfmpegService()
    {
        _ffmpegPath = FfmpegLocator.Locate();
    }

    public string FfmpegPath => _ffmpegPath;

    public async Task<VideoProbe> ProbeAsync(string path, CancellationToken ct = default)
    {
        if (!File.Exists(path)) throw new FfmpegException("本地文件不存在：" + path);
        var result = await RunAsync(new[]
        {
            "-hide_banner", "-i", path
        }, TimeSpan.FromSeconds(20), null, ct, allowNonZero: true);

        var stderr = result.StdErr;
        var duration = ParseDuration(stderr);
        var width = 0;
        var height = 0;
        var fps = 0.0;
        var hasAudio = stderr.Contains("Audio:", StringComparison.OrdinalIgnoreCase);

        var videoLine = stderr.Split('\n').FirstOrDefault(l => l.Contains("Video:", StringComparison.OrdinalIgnoreCase));
        if (videoLine != null)
        {
            var m = Regex.Match(videoLine, @"(\d{2,5})x(\d{2,5})");
            if (m.Success)
            {
                width = int.Parse(m.Groups[1].Value, CultureInfo.InvariantCulture);
                height = int.Parse(m.Groups[2].Value, CultureInfo.InvariantCulture);
            }
            var fpsMatch = Regex.Match(videoLine, @"([\d.]+)\s*fps");
            if (fpsMatch.Success)
                fps = double.Parse(fpsMatch.Groups[1].Value, CultureInfo.InvariantCulture);
        }

        if (width <= 0 || height <= 0)
            throw new FfmpegException("无法读取视频尺寸：" + FirstLine(stderr));

        var rotation = ParseRotation(stderr);
        var rotated = Math.Abs(rotation) % 180 == 90;
        var displayWidth = rotated ? height : width;
        var displayHeight = rotated ? width : height;

        if (duration <= 0)
        {
            // 少数流没有 Duration 行；给一个保守值，仅影响进度条。
            duration = 1.0;
        }

        return new VideoProbe(width, height, displayWidth, displayHeight, duration, fps, rotation, hasAudio);
    }

    public async Task TranscodeAsync(
        string sourcePath,
        string outputPath,
        VideoProbe probe,
        Action<double>? onProgress,
        CancellationToken ct = default)
    {
        var scale = Math.Min(1.0, 960.0 / Math.Max(probe.DisplayWidth, probe.DisplayHeight));
        var outW = Math.Max(2, (int)Math.Round(probe.DisplayWidth * scale, MidpointRounding.AwayFromZero));
        var outH = Math.Max(2, (int)Math.Round(probe.DisplayHeight * scale, MidpointRounding.AwayFromZero));
        if (outW % 2 != 0) outW--;
        if (outH % 2 != 0) outH--;
        outW = Math.Max(2, outW);
        outH = Math.Max(2, outH);

        // AVVideoAverageBitRateKey 的单位是 bit/s；ffmpeg 的 -b:v 后缀 k 表示 kbit/s。
        var bitrateKbps = (int)Math.Max(
            1_000 * Math.Min((double)outW * outH / (960 * 540), 1),
            400);
        var fps = probe.Fps > 0 ? Math.Max(15, (int)Math.Round(probe.Fps)) : 30;
        var gop = Math.Max(2, fps * 2);

        var args = new List<string>
        {
            "-y", "-hide_banner", "-loglevel", "warning",
            "-i", sourcePath,
            "-map", "0:v:0"
        };
        if (probe.HasAudio)
            args.AddRange(new[] { "-map", "0:a:0?" });
        else
            args.Add("-an");

        args.AddRange(new[]
        {
            "-vf", $"scale={outW}:{outH}:flags=lanczos",
            "-c:v", "libx264",
            "-preset", "medium",
            "-b:v", $"{bitrateKbps}k",
            "-g", gop.ToString(CultureInfo.InvariantCulture),
            "-keyint_min", gop.ToString(CultureInfo.InvariantCulture),
            "-sc_threshold", "0",
            "-profile:v", "high",
            "-pix_fmt", "yuv420p"
        });

        if (probe.HasAudio)
        {
            args.AddRange(new[]
            {
                "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-ac", "2"
            });
        }

        args.AddRange(new[]
        {
            "-movflags", "+faststart",
            "-max_muxing_queue_size", "1024",
            "-progress", "pipe:1", "-nostats",
            outputPath
        });

        var result = await RunAsync(
            args,
            TimeSpan.FromSeconds(180),
            line =>
            {
                if (onProgress == null) return;
                var time = ParseProgressSeconds(line);
                if (time > 0 && probe.DurationSeconds > 0)
                    onProgress(Math.Clamp(time / probe.DurationSeconds, 0, 1));
            },
            ct);

        if (!File.Exists(outputPath) || new FileInfo(outputPath).Length <= 0)
            throw new FfmpegException("视频转码失败：" + FirstLine(result.StdErr));

        // 输出自检：确保不是把原文件改成 .mp4 的假转码。
        var outProbe = await ProbeAsync(outputPath, ct);
        if (Math.Abs(outProbe.DisplayWidth - outW) > 2 || Math.Abs(outProbe.DisplayHeight - outH) > 2)
            throw new FfmpegException($"视频转码失败：输出尺寸异常 {outProbe.DisplayWidth}x{outProbe.DisplayHeight}");
    }

    public async Task<string?> MakeThumbnailPngAsync(string sourcePath, string outputPng, CancellationToken ct = default)
    {
        foreach (var seek in new[] { "0.1", "0" })
        {
            var result = await RunAsync(new[]
            {
                "-y", "-hide_banner", "-loglevel", "error",
                "-ss", seek,
                "-i", sourcePath,
                "-frames:v", "1",
                "-vf", "scale=640:640:force_original_aspect_ratio=decrease",
                "-f", "image2", "-vcodec", "png",
                outputPng
            }, TimeSpan.FromSeconds(30), null, ct, allowNonZero: true);

            if (File.Exists(outputPng) && new FileInfo(outputPng).Length > 0)
                return outputPng;
        }
        return null;
    }

    public async Task ConvertImageToPngAsync(string sourcePath, string outputPng, CancellationToken ct = default)
    {
        var result = await RunAsync(new[]
        {
            "-y", "-hide_banner", "-loglevel", "error",
            "-i", sourcePath,
            "-frames:v", "1",
            "-f", "image2", "-vcodec", "png",
            outputPng
        }, TimeSpan.FromSeconds(30), null, ct, allowNonZero: true);

        if (!File.Exists(outputPng) || new FileInfo(outputPng).Length <= 0)
            throw new FfmpegException("图片解码失败：" + FirstLine(result.StdErr));
    }

    private async Task<RunResult> RunAsync(
        IReadOnlyList<string> args,
        TimeSpan timeout,
        Action<string>? onStdOutLine,
        CancellationToken ct,
        bool allowNonZero = false)
    {
        if (!File.Exists(_ffmpegPath))
            throw new FfmpegException("未找到 ffmpeg：" + _ffmpegPath);

        using var process = new Process
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = _ffmpegPath,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8
            }
        };
        foreach (var arg in args) process.StartInfo.ArgumentList.Add(arg);

        if (!process.Start())
            throw new FfmpegException("无法启动 ffmpeg");

        var stderrTask = process.StandardError.ReadToEndAsync();
        var stdoutTask = Task.Run(async () =>
        {
            string? line;
            while ((line = await process.StandardOutput.ReadLineAsync().ConfigureAwait(false)) != null)
                onStdOutLine?.Invoke(line);
        }, ct);

        var timeoutTask = Task.Delay(timeout, ct);
        var waitTask = process.WaitForExitAsync(ct);
        var completed = await Task.WhenAny(waitTask, timeoutTask);
        if (completed == timeoutTask)
        {
            if (ct.IsCancellationRequested)
            {
                try { process.Kill(true); } catch { }
                ct.ThrowIfCancellationRequested();
            }
            if (!process.HasExited)
            {
                try { process.Kill(true); } catch { }
                throw new FfmpegException("视频转码超时（超过 " + (int)timeout.TotalSeconds + " 秒）");
            }
        }

        try
        {
            await waitTask;
        }
        catch (OperationCanceledException)
        {
            try { process.Kill(true); } catch { }
            throw;
        }
        await stdoutTask;
        var stderr = await stderrTask;

        if (!allowNonZero && process.ExitCode != 0)
            throw new FfmpegException("ffmpeg 执行失败：" + FirstLine(stderr));

        return new RunResult(process.ExitCode, stderr);
    }

    private static double ParseDuration(string stderr)
    {
        var m = Regex.Match(stderr, @"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)");
        if (!m.Success) return 0;
        var h = int.Parse(m.Groups[1].Value, CultureInfo.InvariantCulture);
        var min = int.Parse(m.Groups[2].Value, CultureInfo.InvariantCulture);
        var sec = double.Parse(m.Groups[3].Value, CultureInfo.InvariantCulture);
        return h * 3600 + min * 60 + sec;
    }

    private static int ParseRotation(string stderr)
    {
        var m = Regex.Match(stderr, @"rotate\s*:\s*(-?\d+)");
        if (m.Success) return int.Parse(m.Groups[1].Value, CultureInfo.InvariantCulture);
        m = Regex.Match(stderr, @"rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees");
        if (m.Success) return (int)Math.Round(double.Parse(m.Groups[1].Value, CultureInfo.InvariantCulture));
        return 0;
    }

    private static double ParseProgressSeconds(string line)
    {
        var idx = line.IndexOf('=');
        if (idx < 0) return 0;
        var key = line[..idx];
        var value = line[(idx + 1)..];
        if (key is "out_time_us" or "out_time_ms")
        {
            if (long.TryParse(value, out var us) && us > 0)
                return us / 1_000_000.0;
        }
        if (key == "out_time")
        {
            var parts = value.Split(':');
            if (parts.Length == 3)
            {
                var h = int.TryParse(parts[0], out var hh) ? hh : 0;
                var m = int.TryParse(parts[1], out var mm) ? mm : 0;
                var s = double.TryParse(parts[2], NumberStyles.Float, CultureInfo.InvariantCulture, out var ss) ? ss : 0;
                return h * 3600 + m * 60 + s;
            }
        }
        return 0;
    }

    private static string FirstLine(string text)
    {
        var line = text.Split('\n').LastOrDefault(l => l.Trim().Length > 0) ?? "";
        return line.Trim();
    }

    private sealed record RunResult(int ExitCode, string StdErr);
}

public static class FfmpegLocator
{
    private static string? _cached;

    public static string Locate()
    {
        if (_cached != null) return _cached;

        var env = Environment.GetEnvironmentVariable("GONGYU_FFMPEG");
        if (!string.IsNullOrWhiteSpace(env) && File.Exists(env))
            return _cached = env;

        if (OperatingSystem.IsWindows())
        {
            var beside = Path.Combine(AppContext.BaseDirectory, "ffmpeg.exe");
            if (File.Exists(beside)) return _cached = beside;
            return _cached = ExtractEmbeddedWindowsFfmpeg();
        }

        foreach (var candidate in new[] { "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg" })
            if (File.Exists(candidate)) return _cached = candidate;

        throw new FfmpegException("未找到 ffmpeg，请设置 GONGYU_FFMPEG 环境变量");
    }

    private static string ExtractEmbeddedWindowsFfmpeg()
    {
        AppPaths.EnsureDirectories();
        var asm = Assembly.GetExecutingAssembly();
        using var stream = asm.GetManifestResourceStream("GongyuPcUploader.ffmpeg.exe")
                           ?? throw new FfmpegException("内置 ffmpeg 资源缺失");
        var sha = Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant();
        stream.Position = 0;
        var target = Path.Combine(AppPaths.BinRoot, $"ffmpeg-{sha[..16]}.exe");
        if (File.Exists(target) && new FileInfo(target).Length == stream.Length)
            return target;

        var tmp = target + ".tmp";
        using (var file = new FileStream(tmp, FileMode.Create, FileAccess.Write, FileShare.None))
            stream.CopyTo(file);
        if (File.Exists(target)) File.Delete(target);
        File.Move(tmp, target);
        return target;
    }
}
