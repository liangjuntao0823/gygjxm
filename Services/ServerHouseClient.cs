using System.Net;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

/// <summary>
/// 公寓管家新服务器（/api/house）客户端。
/// 旧版工具走 COS + SCF；服务器版全部改为 Bearer 鉴权 + 房源 HTTP 接口，
/// 媒体直接落 /opt/meter-watch/media_v2/houses/&lt;房号&gt;/。
/// </summary>
public sealed class ServerHouseClient : IDisposable
{
    private readonly AppSettings _settings;
    private readonly HttpClient _http;
    private string _token;

    public ServerHouseClient(AppSettings settings, string? tokenOverride = null)
    {
        _settings = settings.Copy();
        _token = (tokenOverride ?? _settings.ServerToken ?? "").Trim();
        // 大视频要长超时，但不能无限等；30 分钟覆盖常见 4K 素材。
        _http = new HttpClient { Timeout = TimeSpan.FromMinutes(30) };
    }

    public string ServerUrl => _settings.EffectiveServerUrl;
    public bool HasToken => !string.IsNullOrWhiteSpace(_token);

    /// <summary>授权码换长期令牌；成功后由调用方保存到本机设置。</summary>
    public async Task<string> EnrollAsync(string code, string username, CancellationToken ct = default)
    {
        var trimmed = (code ?? "").Trim();
        if (trimmed.Length == 0) throw new UploadException("请填写服务器授权码");
        var payload = new Dictionary<string, object?>
        {
            ["code"] = trimmed,
            ["device"] = "Windows",
            ["username"] = string.IsNullOrWhiteSpace(username) ? "测试用户" : username.Trim()
        };
        var (status, body) = await SendJsonAsync(HttpMethod.Post, "/api/meter/enroll", payload, auth: false, ct);
        if (status == HttpStatusCode.Forbidden)
            throw new UploadException("授权码不正确");
        if (status == (HttpStatusCode)429)
            throw new UploadException("尝试过于频繁，请稍后再试");
        if (!IsSuccess(status))
            throw new UploadException(FormatError(status, body, "接入服务器失败"));
        using var doc = JsonDocument.Parse(body);
        if (!doc.RootElement.TryGetProperty("token", out var tokenNode)
            || tokenNode.ValueKind != JsonValueKind.String
            || string.IsNullOrWhiteSpace(tokenNode.GetString()))
            throw new UploadException("服务器未返回授权令牌");
        _token = tokenNode.GetString()!.Trim();
        return _token;
    }

    public async Task<(int Total, int Tower1, int Tower2)> GetStatsAsync(CancellationToken ct = default)
    {
        var (status, body) = await SendJsonAsync(HttpMethod.Get, "/api/house/stats", null, auth: true, ct);
        if (status is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(status));
        if (!IsSuccess(status)) throw new UploadException(FormatError(status, body, "读取服务器统计失败"));
        using var doc = JsonDocument.Parse(body);
        var root = doc.RootElement;
        return (GetInt(root, "total"), GetInt(root, "tower1"), GetInt(root, "tower2"));
    }

    public async Task<List<CloudOpsRecord>> FetchOpsAsync(int limit = 200, CancellationToken ct = default)
    {
        var (status, body) = await SendJsonAsync(HttpMethod.Get,
            $"/api/house/ops?limit={Math.Clamp(limit, 1, 500)}", null, auth: true, ct);
        if (status is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(status));
        if (!IsSuccess(status)) throw new UploadException(FormatError(status, body, "读取服务器操作日志失败"));
        using var doc = JsonDocument.Parse(body);
        var list = new List<CloudOpsRecord>();
        if (!doc.RootElement.TryGetProperty("records", out var records)
            || records.ValueKind != JsonValueKind.Array) return list;
        foreach (var item in records.EnumerateArray())
        {
            list.Add(new CloudOpsRecord
            {
                Time = GetString(item, "t"),
                Op = GetString(item, "op"),
                Room = GetString(item, "room"),
                User = GetString(item, "user"),
                Detail = GetString(item, "detail")
            });
        }
        return list;
    }

    /// <summary>
    /// v1.2：PC 端上传成功后补一条服务器操作日志。
    /// 此前 PC 只写房源/账本，不写 ops，后台与 App 的“服务器操作日志”看不到 PC 动作。
    /// </summary>
    public async Task AppendOpsAsync(string category, string action, string result,
                                     string detail, string room, CancellationToken ct = default)
    {
        var payload = new Dictionary<string, object?>
        {
            ["category"] = category,
            ["action"] = action,
            ["result"] = result,
            ["detail"] = detail,
            ["room"] = room,
            ["operator"] = AppSettings.PcOperator
        };
        var (status, body) = await SendJsonAsync(HttpMethod.Post, "/api/house/ops", payload, auth: true, ct);
        if (status is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(status));
        if (!IsSuccess(status)) throw new UploadException(FormatError(status, body, "写入服务器操作日志失败"));
    }

    /// <summary>按房号读取一套房；不存在返回 null，网络/鉴权错误抛出。</summary>
    public async Task<CloudHouseRecord?> GetHouseAsync(string roomKey, CancellationToken ct = default)
    {
        var path = "/api/house/houses/" + Uri.EscapeDataString(roomKey);
        var (status, body) = await SendJsonAsync(HttpMethod.Get, path, null, auth: true, ct);
        if (status == HttpStatusCode.NotFound) return null;
        if (status is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(status));
        if (!IsSuccess(status)) throw new UploadException(FormatError(status, body, "读取房源失败"));
        using var doc = JsonDocument.Parse(body);
        return MapHouse(doc.RootElement);
    }

    /// <summary>全量房源清单；按服务端固定快照游标翻页，避免 500 套上限漏房。</summary>
    public async Task<List<CloudHouseRecord>> ListHousesAsync(CancellationToken ct = default)
    {
        var all = new List<CloudHouseRecord>();
        string cursor = "";
        int until = 0;
        for (var page = 0; page < 30; page++)
        {
            var query = "/api/house/houses?pageSize=500";
            if (!string.IsNullOrWhiteSpace(cursor))
                query += "&cursor=" + Uri.EscapeDataString(cursor);
            if (until > 0) query += "&until=" + until;
            var (status, body) = await SendJsonAsync(HttpMethod.Get, query, null, auth: true, ct);
            if (status is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
                throw new UploadException(AuthMessage(status));
            if (!IsSuccess(status)) throw new UploadException(FormatError(status, body, "读取房源清单失败"));
            using var doc = JsonDocument.Parse(body);
            var root = doc.RootElement;
            if (root.TryGetProperty("ok", out var okNode) && okNode.ValueKind == JsonValueKind.False)
                throw new UploadException(FormatError(status, body, "读取房源清单失败"));
            if (until <= 0) until = GetInt(root, "topRevision");
            if (!root.TryGetProperty("houses", out var houses) || houses.ValueKind != JsonValueKind.Array)
                break;
            foreach (var item in houses.EnumerateArray())
            {
                var record = MapHouse(item);
                if (!string.IsNullOrWhiteSpace(record.RoomKey)) all.Add(record);
            }
            var next = GetString(root, "nextCursor");
            if (string.IsNullOrWhiteSpace(next) || next == cursor) break;
            cursor = next;
        }
        return all;
    }

    /// <summary>上传一个媒体文件；返回服务器实际落盘引用。</summary>
    public async Task<ServerMediaRef> UploadMediaAsync(
        string roomKey,
        string filePath,
        string uploadName,
        string kind,
        string houseUid,
        Action<long, long>? onProgress,
        CancellationToken ct = default)
    {
        if (!File.Exists(filePath)) throw new UploadException("本地文件不存在：" + filePath);
        var sha = await ComputeSha256Async(filePath, ct);
        var length = new FileInfo(filePath).Length;
        var path = "/api/house/media/" + Uri.EscapeDataString(roomKey);

        using var request = new HttpRequestMessage(HttpMethod.Post, BuildUri(path));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _token);
        request.Headers.TryAddWithoutValidation("X-File-Name", Uri.EscapeDataString(uploadName));
        request.Headers.TryAddWithoutValidation("X-Kind", kind);
        request.Headers.TryAddWithoutValidation("X-Content-SHA256", sha);
        if (!string.IsNullOrWhiteSpace(houseUid))
            request.Headers.TryAddWithoutValidation("X-House-UID", houseUid);
        request.Content = new ProgressFileContent(filePath, length, onProgress);

        using var response = await _http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
        var body = await response.Content.ReadAsStringAsync(ct);
        if (response.StatusCode is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(response.StatusCode));
        if (!response.IsSuccessStatusCode)
            throw new UploadException(FormatError(response.StatusCode, body, "媒体上传失败"));
        using var doc = JsonDocument.Parse(body);
        var root = doc.RootElement;
        if (!root.TryGetProperty("objectKey", out var keyNode)
            || keyNode.ValueKind != JsonValueKind.String
            || string.IsNullOrWhiteSpace(keyNode.GetString()))
            throw new UploadException("服务器未返回媒体引用");
        return new ServerMediaRef
        {
            ObjectKey = keyNode.GetString()!,
            FileName = GetString(root, "fileName") is { Length: > 0 } name ? name : uploadName,
            Kind = GetString(root, "kind") is { Length: > 0 } actualKind ? actualKind : kind,
            Deduplicated = root.TryGetProperty("deduplicated", out var dedup)
                           && dedup.ValueKind == JsonValueKind.True
        };
    }

    public async Task<byte[]?> GetMediaBytesAsync(string roomKey, string fileName, CancellationToken ct = default)
    {
        var path = "/api/house/media/" + Uri.EscapeDataString(roomKey) + "/" + Uri.EscapeDataString(fileName);
        using var request = new HttpRequestMessage(HttpMethod.Get, BuildUri(path));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _token);
        using var response = await _http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
        if (response.StatusCode == HttpStatusCode.NotFound) return null;
        if (response.StatusCode is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(response.StatusCode));
        if (!response.IsSuccessStatusCode)
            throw new UploadException($"读取媒体失败（服务器 {(int)response.StatusCode}）");
        return await response.Content.ReadAsByteArrayAsync(ct);
    }

    public async Task DeleteMediaAsync(string roomKey, string fileName, CancellationToken ct = default)
    {
        var path = "/api/house/media/" + Uri.EscapeDataString(roomKey) + "/" + Uri.EscapeDataString(fileName);
        using var request = new HttpRequestMessage(HttpMethod.Delete, BuildUri(path));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _token);
        request.Content = new StringContent(JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["operator"] = AppSettings.PcOperator,
            ["originDeviceId"] = AppSettings.PcOriginDeviceId
        }), Encoding.UTF8, "application/json");
        using var response = await _http.SendAsync(request, ct);
        // 媒体引用已被房源更新移除时，这里只负责删磁盘文件；404 视为已不存在。
        if (response.StatusCode == HttpStatusCode.NotFound) return;
        if (response.StatusCode is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(response.StatusCode));
        if (!response.IsSuccessStatusCode)
        {
            var body = await response.Content.ReadAsStringAsync(ct);
            throw new UploadException(FormatError(response.StatusCode, body, "删除旧媒体失败"));
        }
    }

    public async Task<CloudHouseRecord> UpsertHouseAsync(
        string roomKey,
        string roomNo,
        int tower,
        string landlord,
        string layout,
        int price,
        string password,
        string remark,
        string status,
        IReadOnlyList<ServerMediaRef> media,
        bool createOnly,
        int? expectedRevision,
        IReadOnlyList<string>? baseMedia,
        IReadOnlyList<string>? removedMedia,
        string? houseUid,
        CancellationToken ct = default)
    {
        var payload = new Dictionary<string, object?>
        {
            ["roomKey"] = roomKey,
            ["roomNo"] = roomNo,
            ["tower"] = tower,
            ["landlord"] = landlord,
            ["layout"] = layout,
            ["price"] = price,
            ["password"] = password,
            ["remark"] = remark,
            ["status"] = status,
            ["operator"] = AppSettings.PcOperator,
            ["originDeviceId"] = AppSettings.PcOriginDeviceId,
            ["createOnly"] = createOnly,
            ["media"] = media.Select((m, index) => new Dictionary<string, object?>
            {
                ["objectKey"] = m.ObjectKey,
                ["fileName"] = m.FileName,
                ["kind"] = m.Kind,
                ["sortOrder"] = index
            }).ToList()
        };
        if (expectedRevision.HasValue) payload["expectedRevision"] = expectedRevision.Value;
        if (baseMedia != null) payload["baseMedia"] = baseMedia.ToList();
        if (removedMedia is { Count: > 0 }) payload["removedMedia"] = removedMedia.ToList();
        if (!string.IsNullOrWhiteSpace(houseUid)) payload["houseUid"] = houseUid;

        var (httpStatus, body) = await SendJsonAsync(HttpMethod.Post, "/api/house/houses", payload, auth: true, ct);
        if (httpStatus is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
            throw new UploadException(AuthMessage(httpStatus));
        if (!IsSuccess(httpStatus))
            throw new UploadException(FormatError(httpStatus, body, "写入房源失败"));

        using var doc = JsonDocument.Parse(body);
        var root = doc.RootElement;
        if (!root.TryGetProperty("results", out var results)
            || results.ValueKind != JsonValueKind.Array
            || results.GetArrayLength() == 0)
            throw new UploadException("服务器未返回房源写入结果");
        var result = results[0];
        if (result.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.False)
        {
            var error = GetString(result, "error");
            if (error == "duplicate_room")
            {
                var existing = await GetHouseAsync(roomKey, ct);
                if (existing != null) throw new DuplicateRoomException(existing);
                throw new UploadException(GetString(result, "detail") is { Length: > 0 } d
                    ? d : $"房号 {roomKey} 已存在");
            }
            var detail = GetString(result, "detail");
            throw new UploadException(detail.Length > 0 ? detail : $"写入房源失败：{error}");
        }
        if (result.TryGetProperty("house", out var house) && house.ValueKind == JsonValueKind.Object)
            return MapHouse(house);
        var readBack = await GetHouseAsync(roomKey, ct);
        return readBack ?? throw new UploadException("房源写入后读取失败");
    }

    private async Task<(HttpStatusCode Status, string Body)> SendJsonAsync(
        HttpMethod method,
        string path,
        object? payload,
        bool auth,
        CancellationToken ct)
    {
        using var request = new HttpRequestMessage(method, BuildUri(path));
        if (auth)
        {
            if (!HasToken) throw new UploadException("尚未完成服务器授权，请先在设置里填写授权码并连接");
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _token);
        }
        if (payload != null)
        {
            var json = JsonSerializer.Serialize(payload);
            request.Content = new StringContent(json, Encoding.UTF8, "application/json");
        }
        using var response = await _http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
        var body = await response.Content.ReadAsStringAsync(ct);
        return (response.StatusCode, body);
    }

    private Uri BuildUri(string path)
    {
        var baseUrl = _settings.EffectiveServerUrl;
        if (!Uri.TryCreate(baseUrl, UriKind.Absolute, out var baseUri)
            || (baseUri.Scheme != Uri.UriSchemeHttp && baseUri.Scheme != Uri.UriSchemeHttps))
            throw new UploadException("服务器地址格式不正确，请填写 http:// 或 https:// 开头地址");
        return new Uri(baseUrl + path, UriKind.Absolute);
    }

    private static CloudHouseRecord MapHouse(JsonElement element)
    {
        var record = new CloudHouseRecord
        {
            RoomKey = GetString(element, "roomKey"),
            RoomNo = GetString(element, "roomNo"),
            Tower = GetInt(element, "tower"),
            Landlord = GetString(element, "landlord"),
            Layout = GetString(element, "layout"),
            Price = GetInt(element, "price"),
            Password = GetString(element, "password"),
            Remark = GetString(element, "remark"),
            Status = GetString(element, "status") is { Length: > 0 } s ? s : "available",
            UpdatedBy = GetString(element, "updatedBy"),
            UpdatedAtIso = GetString(element, "updatedAt"),
            Revision = GetInt(element, "revision"),
            HouseUid = GetString(element, "houseUid")
        };
        record.UpdatedAt = AppleTime.FromIso(record.UpdatedAtIso);
        if (element.TryGetProperty("media", out var media) && media.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in media.EnumerateArray())
            {
                record.ServerMedia.Add(new ServerMediaRef
                {
                    ObjectKey = GetString(item, "objectKey"),
                    FileName = GetString(item, "fileName"),
                    Kind = GetString(item, "kind") is { Length: > 0 } k ? k : "image",
                    SortOrder = GetInt(item, "sortOrder")
                });
            }
            record.MediaNames = record.ServerMedia
                .Select(m => m.FileName)
                .Where(n => !string.IsNullOrWhiteSpace(n))
                .ToList();
        }
        return record;
    }

    private static string AuthMessage(HttpStatusCode status) => status == HttpStatusCode.Unauthorized
        ? "服务器令牌已失效，请重新填写授权码并连接"
        : "该授权码没有房源访问权限，请联系管理员开通";

    private static bool IsSuccess(HttpStatusCode status) => (int)status is >= 200 and < 300;

    private static string FormatError(HttpStatusCode status, string body, string fallback)
    {
        try
        {
            using var doc = JsonDocument.Parse(body);
            var root = doc.RootElement;
            var detail = GetString(root, "detail");
            if (detail.Length > 0) return detail;
            var error = GetString(root, "error");
            if (error.Length > 0) return $"{fallback}：{error}";
        }
        catch
        {
            // 非 JSON 响应按原始文本截断展示。
        }
        var snippet = (body ?? "").Trim();
        if (snippet.Length > 160) snippet = snippet[..160];
        return snippet.Length > 0 ? $"{fallback}（服务器 {(int)status}）：{snippet}" : $"{fallback}（服务器 {(int)status}）";
    }

    private static string GetString(JsonElement element, string name) =>
        element.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.String
            ? value.GetString() ?? ""
            : "";

    private static int GetInt(JsonElement element, string name)
    {
        if (!element.TryGetProperty(name, out var value)) return 0;
        if (value.ValueKind == JsonValueKind.Number && value.TryGetInt32(out var number)) return number;
        if (value.ValueKind == JsonValueKind.String && int.TryParse(value.GetString(), out number)) return number;
        return 0;
    }

    private static async Task<string> ComputeSha256Async(string path, CancellationToken ct)
    {
        await using var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read,
            1024 * 1024, FileOptions.Asynchronous | FileOptions.SequentialScan);
        var hash = await SHA256.HashDataAsync(fs, ct);
        return Convert.ToHexString(hash).ToLowerInvariant();
    }

    public void Dispose() => _http.Dispose();
}

/// <summary>带进度的文件流内容；大视频不整段读入内存。</summary>
internal sealed class ProgressFileContent : HttpContent
{
    private readonly string _path;
    private readonly long _length;
    private readonly Action<long, long>? _onProgress;

    public ProgressFileContent(string path, long length, Action<long, long>? onProgress)
    {
        _path = path;
        _length = length;
        _onProgress = onProgress;
        Headers.ContentType = new MediaTypeHeaderValue("application/octet-stream");
    }

    protected override async Task SerializeToStreamAsync(Stream stream, TransportContext? context)
        => await CopyToAsync(stream, CancellationToken.None);

    protected override async Task SerializeToStreamAsync(Stream stream, TransportContext? context,
        CancellationToken cancellationToken)
        => await CopyToAsync(stream, cancellationToken);

    private new async Task CopyToAsync(Stream target, CancellationToken ct)
    {
        await using var source = new FileStream(_path, FileMode.Open, FileAccess.Read, FileShare.Read,
            1024 * 1024, FileOptions.Asynchronous | FileOptions.SequentialScan);
        var buffer = new byte[256 * 1024];
        long sent = 0;
        int read;
        while ((read = await source.ReadAsync(buffer.AsMemory(0, buffer.Length), ct)) > 0)
        {
            await target.WriteAsync(buffer.AsMemory(0, read), ct);
            sent += read;
            _onProgress?.Invoke(sent, _length);
        }
    }

    protected override bool TryComputeLength(out long length)
    {
        length = _length;
        return true;
    }
}
