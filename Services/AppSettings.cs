using System.Text.Json;
using System.Text.Json.Serialization;

namespace GongyuPcUploader.Services;

public sealed class AppSettings
{
    public const string PcOperator = "pc端";
    /// <summary>电脑端固定设备标识，服务端用于区分写入来源。</summary>
    public const string PcOriginDeviceId = "pc-uploader";

    [JsonPropertyName("ownerUsername")] public string OwnerUsername { get; set; } = "测试用户";
    /// <summary>公寓管家服务器根地址，例如 http://your-server.example.com:8082。</summary>
    [JsonPropertyName("serverUrl")] public string ServerUrl { get; set; } = "http://your-server.example.com:8082";
    /// <summary>授权码换来的长期 Bearer 令牌；只存本机，不在界面显示。</summary>
    [JsonPropertyName("serverToken")] public string ServerToken { get; set; } = "";
    [JsonPropertyName("compressMedia")] public bool CompressMedia { get; set; } = true;

    public string EffectiveServerUrl => (ServerUrl ?? "").Trim().TrimEnd('/');

    public AppSettings Copy() => new()
    {
        OwnerUsername = OwnerUsername,
        ServerUrl = ServerUrl,
        ServerToken = ServerToken,
        CompressMedia = CompressMedia
    };

    public void Normalize()
    {
        OwnerUsername = string.IsNullOrWhiteSpace(OwnerUsername) ? "测试用户" : OwnerUsername.Trim();
        ServerUrl = string.IsNullOrWhiteSpace(ServerUrl)
            ? "http://your-server.example.com:8082"
            : ServerUrl.Trim().TrimEnd('/');
        ServerToken = (ServerToken ?? "").Trim();
    }

    public bool IsCloudConfigured =>
        !string.IsNullOrWhiteSpace(EffectiveServerUrl) &&
        !string.IsNullOrWhiteSpace(ServerToken);

    public static AppSettings Default() => new();
}

public static class SettingsService
{
    private static readonly JsonSerializerOptions Options = new()
    {
        WriteIndented = true,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    public static string SettingsPath => Path.Combine(AppPaths.Root, "settings.json");

    public static AppSettings Load()
    {
        try
        {
            AppPaths.EnsureDirectories();
            if (!File.Exists(SettingsPath)) return AppSettings.Default();
            var json = File.ReadAllText(SettingsPath);
            var s = JsonSerializer.Deserialize<AppSettings>(json, Options);
            if (s == null) return AppSettings.Default();
            s.Normalize();
            // 旧版 settings.json 里可能有 COS SecretId/SecretKey、云函数地址和后台口令；
            // 读入后立刻按新结构重写，避免这些旧凭据继续留在用户电脑上。
            if (ContainsLegacyCosFields(json))
            {
                try { Save(s); } catch (Exception ex) { LogService.Warn("清理旧版 COS 配置失败：" + ex.Message); }
            }
            return s;
        }
        catch (Exception ex)
        {
            LogService.Error("读取设置失败，使用默认配置", ex);
            return AppSettings.Default();
        }
    }

    private static bool ContainsLegacyCosFields(string json)
    {
        try
        {
            using var doc = JsonDocument.Parse(json);
            foreach (var name in new[]
                     {
                         "bucket", "region", "secretId", "secretKey", "customDomain",
                         "functionUrl", "adminHash"
                     })
            {
                if (doc.RootElement.TryGetProperty(name, out _)) return true;
            }
        }
        catch
        {
            // 坏 JSON 交给上层使用默认配置。
        }
        return false;
    }

    public static void Save(AppSettings settings)
    {
        settings.Normalize();
        AppPaths.EnsureDirectories();
        var tmp = SettingsPath + ".tmp";
        File.WriteAllText(tmp, JsonSerializer.Serialize(settings, Options));
        File.Move(tmp, SettingsPath, overwrite: true);
    }
}

public static class AppPaths
{
    public static string Root { get; } = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
        "GongyuPcUploader");

    public static string StageRoot { get; } = Path.Combine(Root, "stage");
    public static string LogsRoot { get; } = Path.Combine(Root, "logs");
    public static string BinRoot { get; } = Path.Combine(Root, "bin");
    public static string PendingPath { get; } = Path.Combine(Root, "pending.json");
    public static string PendingMediaPath { get; } = Path.Combine(Root, "pending-media.json");

    public static void EnsureDirectories()
    {
        Directory.CreateDirectory(Root);
        Directory.CreateDirectory(StageRoot);
        Directory.CreateDirectory(LogsRoot);
        Directory.CreateDirectory(BinRoot);
    }
}

public static class LogService
{
    private static readonly object Gate = new();

    public static void Info(string message) => Write("INFO", message, null);
    public static void Warn(string message) => Write("WARN", message, null);
    public static void Error(string message, Exception? ex = null) => Write("ERROR", message, ex);

    private static void Write(string level, string message, Exception? ex)
    {
        try
        {
            AppPaths.EnsureDirectories();
            var file = Path.Combine(AppPaths.LogsRoot, $"app-{DateTime.Now:yyyyMMdd}.log");
            var line = $"{DateTime.Now:yyyy-MM-dd HH:mm:ss.fff} [{level}] {message}";
            if (ex != null) line += Environment.NewLine + ex;
            lock (Gate) File.AppendAllText(file, line + Environment.NewLine);
        }
        catch
        {
            // 日志失败不能影响主流程。
        }
    }
}
