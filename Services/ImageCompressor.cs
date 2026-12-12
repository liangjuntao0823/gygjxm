using SkiaSharp;

namespace GongyuPcUploader.Services;

public sealed record ImagePrepareResult(string Path, int Width, int Height, long Bytes);

public sealed class ImageException : Exception
{
    public ImageException(string message) : base(message) { }
}

public sealed class ImageCompressor
{
    private readonly FfmpegService _ffmpeg;

    public ImageCompressor(FfmpegService ffmpeg)
    {
        _ffmpeg = ffmpeg;
    }

    /// <summary>
    /// 与手机端一致：导入先落 JPEG；开启压缩时长边≤1600、q0.8；关闭压缩时 q0.85、不缩。
    /// 输出始终是 JPEG，文件名由 MediaNaming 生成 .jpg。
    /// </summary>
    public async Task<ImagePrepareResult> PrepareAsync(
        string sourcePath,
        string outputJpg,
        bool compress,
        CancellationToken ct = default)
    {
        if (!File.Exists(sourcePath))
            throw new ImageException("本地文件不存在：" + sourcePath);

        var maxSide = compress ? 1600 : int.MaxValue;
        var quality = compress ? 80 : 85;

        string decodePath = sourcePath;
        string? tempPng = null;
        try
        {
            if (NeedsFfmpegDecode(sourcePath) || !CanDecodeWithSkia(sourcePath))
            {
                tempPng = Path.Combine(Path.GetDirectoryName(outputJpg)!, "decode-" + MediaNaming.NewId() + ".png");
                await _ffmpeg.ConvertImageToPngAsync(sourcePath, tempPng, ct);
                decodePath = tempPng;
            }

            using var codec = SKCodec.Create(decodePath);
            if (codec == null)
                throw new ImageException("图片解码失败：不支持的格式");

            var info = new SKImageInfo(codec.Info.Width, codec.Info.Height, SKColorType.Bgra8888, SKAlphaType.Premul);
            using var decoded = new SKBitmap(info);
            var result = codec.GetPixels(info, decoded.GetPixels());
            if (result != SKCodecResult.Success && result != SKCodecResult.IncompleteInput)
            {
                using var fallback = SKBitmap.Decode(decodePath);
                if (fallback == null) throw new ImageException("图片解码失败：" + result);
                var fallbackBytes = Encode(fallback, codec.EncodedOrigin, maxSide, quality, outputJpg);
                return new ImagePrepareResult(outputJpg, fallbackBytes.Width, fallbackBytes.Height, fallbackBytes.Bytes);
            }

            var bytes = Encode(decoded, codec.EncodedOrigin, maxSide, quality, outputJpg);
            return new ImagePrepareResult(outputJpg, bytes.Width, bytes.Height, bytes.Bytes);
        }
        finally
        {
            if (tempPng != null && File.Exists(tempPng))
            {
                try { File.Delete(tempPng); } catch { }
            }
        }
    }

    public static byte[] MakeThumbnailJpeg(string sourcePath, int maxSide = 160, int quality = 75)
    {
        using var codec = SKCodec.Create(sourcePath) ?? throw new ImageException("缩略图解码失败");
        var info = new SKImageInfo(codec.Info.Width, codec.Info.Height, SKColorType.Bgra8888, SKAlphaType.Premul);
        using var decoded = new SKBitmap(info);
        codec.GetPixels(info, decoded.GetPixels());
        using var image = SKImage.FromBitmap(decoded);
        using var data = image.Encode(SKEncodedImageFormat.Jpeg, quality);
        return data.ToArray();
    }

    public static void EncodeJpegFile(string sourcePath, string outputJpg, int maxSide, int quality)
    {
        using var codec = SKCodec.Create(sourcePath) ?? throw new ImageException("图片解码失败");
        var info = new SKImageInfo(codec.Info.Width, codec.Info.Height, SKColorType.Bgra8888, SKAlphaType.Premul);
        using var decoded = new SKBitmap(info);
        codec.GetPixels(info, decoded.GetPixels());
        Encode(decoded, codec.EncodedOrigin, maxSide, quality, outputJpg);
    }

    private static bool NeedsFfmpegDecode(string path)
    {
        var ext = Path.GetExtension(path).TrimStart('.').ToLowerInvariant();
        return ext is "heic" or "heif" or "avif" or "cr2" or "nef" or "arw";
    }

    private static bool CanDecodeWithSkia(string path)
    {
        try
        {
            using var codec = SKCodec.Create(path);
            return codec != null;
        }
        catch
        {
            return false;
        }
    }

    private static EncodedImage Encode(SKBitmap source, SKEncodedOrigin origin, int maxSide, int quality, string outputJpg)
    {
        using var oriented = ApplyOrientation(source, origin);
        var w = oriented.Width;
        var h = oriented.Height;
        var scale = maxSide == int.MaxValue ? 1.0 : Math.Min((double)maxSide / Math.Max(w, h), 1.0);
        var outW = Math.Max(1, (int)Math.Round(w * scale, MidpointRounding.AwayFromZero));
        var outH = Math.Max(1, (int)Math.Round(h * scale, MidpointRounding.AwayFromZero));

        using var finalBitmap = new SKBitmap(new SKImageInfo(outW, outH, SKColorType.Bgra8888, SKAlphaType.Premul));
        using (var canvas = new SKCanvas(finalBitmap))
        {
            canvas.Clear(SKColors.White);
            using var image = SKImage.FromBitmap(oriented);
            image.ScalePixels(
                finalBitmap.PeekPixels(),
                new SKSamplingOptions(SKFilterMode.Linear, SKMipmapMode.Linear));
        }

        using var finalImage = SKImage.FromBitmap(finalBitmap);
        using var data = finalImage.Encode(SKEncodedImageFormat.Jpeg, quality);
        if (data == null) throw new ImageException("JPEG 编码失败");
        var bytes = data.ToArray();
        File.WriteAllBytes(outputJpg, bytes);
        return new EncodedImage(outW, outH, bytes.LongLength);
    }

    private static SKBitmap ApplyOrientation(SKBitmap source, SKEncodedOrigin origin)
    {
        var w = source.Width;
        var h = source.Height;
        var swap = origin is SKEncodedOrigin.LeftTop or SKEncodedOrigin.RightTop
            or SKEncodedOrigin.RightBottom or SKEncodedOrigin.LeftBottom;
        var tw = swap ? h : w;
        var th = swap ? w : h;

        var target = new SKBitmap(new SKImageInfo(tw, th, SKColorType.Bgra8888, SKAlphaType.Premul));
        using var canvas = new SKCanvas(target);
        canvas.Clear(SKColors.White);

        var m = SKMatrix.CreateIdentity();
        switch (origin)
        {
            case SKEncodedOrigin.TopLeft:
                break;
            case SKEncodedOrigin.TopRight:
                m.ScaleX = -1; m.TransX = w;
                break;
            case SKEncodedOrigin.BottomRight:
                m.ScaleX = -1; m.ScaleY = -1; m.TransX = w; m.TransY = h;
                break;
            case SKEncodedOrigin.BottomLeft:
                m.ScaleY = -1; m.TransY = h;
                break;
            case SKEncodedOrigin.LeftTop: // transpose
                m.ScaleX = 0; m.SkewX = 1; m.SkewY = 1; m.ScaleY = 0;
                break;
            case SKEncodedOrigin.RightTop: // rotate 90 CW
                m.ScaleX = 0; m.SkewX = -1; m.SkewY = 1; m.ScaleY = 0; m.TransX = h;
                break;
            case SKEncodedOrigin.RightBottom: // transverse
                m.ScaleX = 0; m.SkewX = -1; m.SkewY = -1; m.ScaleY = 0; m.TransX = h; m.TransY = w;
                break;
            case SKEncodedOrigin.LeftBottom: // rotate 270 CW
                m.ScaleX = 0; m.SkewX = 1; m.SkewY = -1; m.ScaleY = 0; m.TransY = w;
                break;
        }

        canvas.SetMatrix(m);
        canvas.DrawBitmap(source, 0, 0);
        return target;
    }

    private sealed record EncodedImage(int Width, int Height, long Bytes);
}
