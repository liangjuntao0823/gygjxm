using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;
using GongyuPcUploader.Models;
using GongyuPcUploader.Services;

namespace GongyuPcUploader.Tests;

public static class Program
{
    private static int _passed;
    private static int _failed;

    public static async Task<int> Main()
    {
        TestAppleTime();
        TestRoomKey();
        TestMediaNaming();
        TestSettingsShape();
        TestSettingsMigration();
        TestMediaLogFormat();
        TestIndexBuild();
        await TestServerClient();
        Console.WriteLine($"\n{_passed} passed, {_failed} failed");
        return _failed == 0 ? 0 : 1;
    }

    private static void Check(string name, bool condition, string? detail = null)
    {
        if (condition)
        {
            _passed++;
            Console.WriteLine($"PASS {name}");
        }
        else
        {
            _failed++;
            Console.WriteLine($"FAIL {name}" + (detail == null ? "" : $" -> {detail}"));
        }
    }

    private static void TestAppleTime()
    {
        var seconds = AppleTime.FromIso("2026-12-02T20:00:00+08:00");
        Check("iso time", Math.Abs(seconds - AppleTime.FromIso("2026-12-02T12:00:00Z")) < 0.01);
        Check("iso empty", AppleTime.FromIso(null) == 0);
    }

    private static void TestRoomKey()
    {
        var one = RoomKeyParser.Parse("1-2334上");
        Check("room 1 tower", one.Tower == 1 && one.RoomKey == "1-2334上");
        var two = RoomKeyParser.Parse("2-1418下");
        Check("room 2 tower", two.Tower == 2 && two.RoomKey == "2-1418下");
        var rejected = false;
        try { RoomKeyParser.Parse("2334上"); }
        catch (RoomKeyParseException) { rejected = true; }
        Check("room requires prefix", rejected);
    }

    private static void TestMediaNaming()
    {
        Check("image name", MediaNaming.ImageName("1-2334上", "abc12345").StartsWith("1-2334上-JPG-abc12345"));
        Check("video mp4 name", MediaNaming.CloudVideoName("1-2334上-MOV-abc-1.mov") == "1-2334上-MOV-abc-1.mp4");
        Check("server key", MediaNaming.CloudKey("1-2334上", "a.jpg") == "houses/1-2334上/a.jpg");
    }

    private static void TestSettingsShape()
    {
        var s = new AppSettings();
        s.ServerUrl = "http://127.0.0.1:8082/";
        s.ServerToken = " t ";
        s.Normalize();
        Check("settings url trim", s.EffectiveServerUrl == "http://127.0.0.1:8082");
        Check("settings token trim", s.ServerToken == "t");
        Check("settings configured", s.IsCloudConfigured);
    }

    private static void TestSettingsMigration()
    {
        var path = SettingsService.SettingsPath;
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, """
        {
          "ownerUsername": "测试用户",
          "bucket": "old-bucket-1250000000",
          "region": "ap-guangzhou",
          "secretId": "AKID_OLD",
          "secretKey": "OLD_SECRET",
          "customDomain": "https://old.example.com",
          "functionUrl": "https://old.example.com/upload",
          "adminHash": "old-hash"
        }
        """);
        var loaded = SettingsService.Load();
        var raw = File.ReadAllText(path);
        Check("settings legacy token cleared", loaded.ServerToken == "");
        Check("settings legacy fields removed",
            !raw.Contains("secretKey", StringComparison.Ordinal)
            && !raw.Contains("bucket", StringComparison.Ordinal)
            && raw.Contains("serverUrl", StringComparison.Ordinal));
    }

    private static void TestMediaLogFormat()
    {
        Check("retry detail", HouseMediaLogFormat.RetryDetail(6, true) == "6个媒体补传成功，服务器账本已写入");
        Check("failure detail", HouseMediaLogFormat.FailureDetail(1, 0, "网络不可用").Contains("本机待重试媒体"));
    }

    private static void TestIndexBuild()
    {
        var records = new List<CloudHouseRecord>
        {
            new() { RoomKey = "1-1001上", Landlord = "康", Layout = "单间" },
            new() { RoomKey = "2-1001上", Landlord = "康", Layout = "一房一厅" }
        };
        var index = CloudHouseIndexService.Build(records, records.Select(r => new ManifestRoom
        {
            RoomKey = r.RoomKey, RoomNo = r.RoomNo, Tower = r.Tower
        }));
        Check("index count", index.RoomCount == 2);
        Check("index landlord distinct", index.Landlords.SequenceEqual(new[] { "康" }));
        Check("index layout sorted", index.Layouts.Count == 2);
    }

    private static async Task TestServerClient()
    {
        using var server = new MockServer();
        var settings = new AppSettings
        {
            ServerUrl = server.BaseUrl,
            OwnerUsername = "测试用户"
        };
        using var client = new ServerHouseClient(settings);
        var token = await client.EnrollAsync("123456", "测试用户");
        Check("enroll token", token == "test-token" && client.HasToken);
        var stats = await client.GetStatsAsync();
        Check("stats empty", stats.Total == 0);
        Check("get missing", await client.GetHouseAsync("1-9999") == null);

        var mediaPath = Path.Combine(Path.GetTempPath(), "gongyu-test-" + Guid.NewGuid().ToString("N") + ".jpg");
        var bytes = new byte[] { 1, 2, 3, 4, 5, 6, 7, 8 };
        await File.WriteAllBytesAsync(mediaPath, bytes);
        try
        {
            var media = await client.UploadMediaAsync("1-9999", mediaPath, "测试图.jpg", "image", "", null);
            Check("media key", media.ObjectKey == "houses/1-9999/测试图.jpg", media.ObjectKey);
            Check("media name", media.FileName == "测试图.jpg", media.FileName);
            var downloaded = await client.GetMediaBytesAsync("1-9999", media.FileName);
            Check("media download", downloaded != null && downloaded.SequenceEqual(bytes));

            var record = await client.UpsertHouseAsync(
                "1-9999", "9999", 1, "测试房东", "单间", 1000, "", "", "available",
                new[] { media }, createOnly: true, expectedRevision: null,
                baseMedia: null, removedMedia: null, houseUid: null);
            Check("upsert new", record.RoomKey == "1-9999" && record.Revision == 1 && record.MediaNames.Count == 1);

            var duplicate = false;
            try
            {
                await client.UpsertHouseAsync(
                    "1-9999", "9999", 1, "测试房东", "单间", 1000, "", "", "available",
                    Array.Empty<ServerMediaRef>(), createOnly: true, expectedRevision: null,
                    baseMedia: null, removedMedia: null, houseUid: null);
            }
            catch (DuplicateRoomException ex)
            {
                duplicate = ex.Record.RoomKey == "1-9999";
            }
            Check("upsert duplicate", duplicate);

            var updated = await client.UpsertHouseAsync(
                "1-9999", "9999", 1, "测试房东", "单间", 1200, "", "", "available",
                Array.Empty<ServerMediaRef>(), createOnly: false, expectedRevision: 1,
                baseMedia: new[] { media.ObjectKey }, removedMedia: new[] { media.ObjectKey },
                houseUid: record.HouseUid);
            Check("upsert update", updated.Revision == 2 && updated.Price == 1200 && updated.MediaNames.Count == 0);

            await client.DeleteMediaAsync("1-9999", media.FileName);
            Check("media deleted", await client.GetMediaBytesAsync("1-9999", media.FileName) == null);
            await client.AppendOpsAsync("房源", "新增房源", "成功", "图片 1 个、视频 0 个", "1-9999");
            var ops = await client.FetchOpsAsync();
            Check("ops written", ops.Count == 1 && ops[0].Room == "1-9999" && ops[0].User == "pc端");
            Check("ops readable", ops[0].Detail.Contains("图片 1 个"));

            // v1.2：走完整上传服务，确认“上传成功 → 自动补操作日志”链路。
            using var uploader = new ServerHouseUploadService(new AppSettings
            {
                ServerUrl = server.BaseUrl,
                ServerToken = token,
                OwnerUsername = "测试用户"
            });
            var uploadResult = await uploader.UploadAsync(new UploadRequest
            {
                RoomInput = "1-8888",
                Landlord = "测试房东",
                Layout = "单间",
                PriceText = "1000",
                Status = "available"
            }, new Progress<UploadProgress>());
            Check("upload service success", uploadResult.Success, uploadResult.Message);
            var opsAfterUpload = await client.FetchOpsAsync();
            Check("upload writes ops", opsAfterUpload.Count == 2
                && opsAfterUpload[1].Room == "1-8888"
                && opsAfterUpload[1].Op.Contains("新增房源"), opsAfterUpload.Count.ToString());
        }
        finally
        {
            try { File.Delete(mediaPath); } catch { }
        }
    }
}

/// <summary>本地 HTTP 假服务器：只实现客户端用到的 /api/house 契约，验证请求头/分页/重复/媒体删除。</summary>
internal sealed class MockServer : IDisposable
{
    private readonly HttpListener _listener = new();
    private readonly CancellationTokenSource _cts = new();
    private readonly Task _loop;
    private readonly object _gate = new();
    private readonly Dictionary<string, JsonObject> _houses = new(StringComparer.Ordinal);
    private readonly Dictionary<(string Room, string Name), byte[]> _media = new();
    private readonly List<JsonObject> _ops = new();

    public string BaseUrl { get; }

    public MockServer()
    {
        var port = FreePort();
        BaseUrl = $"http://127.0.0.1:{port}";
        _listener.Prefixes.Add(BaseUrl + "/");
        _listener.Start();
        _loop = Task.Run(LoopAsync);
    }

    private static int FreePort()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var port = ((IPEndPoint)listener.LocalEndpoint).Port;
        listener.Stop();
        return port;
    }

    private async Task LoopAsync()
    {
        while (!_cts.IsCancellationRequested)
        {
            HttpListenerContext ctx;
            try { ctx = await _listener.GetContextAsync(); }
            catch { return; }
            _ = Task.Run(() => Handle(ctx));
        }
    }

    private void Handle(HttpListenerContext ctx)
    {
        try
        {
            var path = Uri.UnescapeDataString(ctx.Request.Url?.AbsolutePath ?? "");
            var method = ctx.Request.HttpMethod;
            if (method == "POST" && path == "/api/meter/enroll")
            {
                var body = ReadJson(ctx);
                if ((string?)body["code"] != "123456")
                {
                    Write(ctx, 403, new JsonObject { ["ok"] = false, ["error"] = "invalid_code" });
                    return;
                }
                Write(ctx, 200, new JsonObject { ["ok"] = true, ["token"] = "test-token", ["token_type"] = "Bearer" });
                return;
            }
            if (!string.Equals(ctx.Request.Headers["Authorization"], "Bearer test-token", StringComparison.Ordinal))
            {
                Write(ctx, 401, new JsonObject { ["ok"] = false, ["error"] = "unauthorized" });
                return;
            }
            if (method == "GET" && path == "/api/house/stats")
            {
                Write(ctx, 200, new JsonObject
                {
                    ["ok"] = true, ["total"] = _houses.Count, ["tower1"] = 0, ["tower2"] = 0, ["pendingOutbox"] = 0
                });
                return;
            }
            if (method == "GET" && path == "/api/house/ops")
            {
                lock (_gate)
                {
                    var arr = new JsonArray();
                    foreach (var op in _ops) arr.Add(op.DeepClone());
                    Write(ctx, 200, new JsonObject { ["ok"] = true, ["records"] = arr });
                }
                return;
            }
            if (method == "POST" && path == "/api/house/ops")
            {
                var body = ReadJson(ctx);
                lock (_gate)
                {
                    _ops.Add(new JsonObject
                    {
                        ["t"] = "2026-12-05 10:00:00",
                        ["op"] = (string?)body["category"] + " · " + (string?)body["action"] + " · " + (string?)body["result"],
                        ["room"] = (string?)body["room"],
                        ["user"] = (string?)body["operator"],
                        ["detail"] = (string?)body["detail"]
                    });
                }
                Write(ctx, 200, new JsonObject { ["ok"] = true });
                return;
            }
            if (method == "GET" && path == "/api/house/houses")
            {
                var list = new JsonArray();
                lock (_gate)
                {
                    foreach (var h in _houses.Values) list.Add(h.DeepClone());
                }
                Write(ctx, 200, new JsonObject
                {
                    ["ok"] = true, ["houses"] = list, ["total"] = list.Count, ["count"] = list.Count,
                    ["topRevision"] = 1, ["currentTopRevision"] = 1, ["nextCursor"] = "", ["hasMore"] = false
                });
                return;
            }
            if (method == "POST" && path == "/api/house/houses")
            {
                var body = ReadJson(ctx);
                var room = (string?)body["roomKey"] ?? "";
                lock (_gate)
                {
                    if (body["createOnly"]?.GetValue<bool>() == true && _houses.ContainsKey(room))
                    {
                        Write(ctx, 200, new JsonObject
                        {
                            ["ok"] = true,
                            ["results"] = new JsonArray(new JsonObject
                            {
                                ["ok"] = false, ["error"] = "duplicate_room", ["detail"] = "exists"
                            })
                        });
                        return;
                    }
                    var revision = _houses.TryGetValue(room, out var old) ? (old["revision"]?.GetValue<int>() ?? 0) + 1 : 1;
                    body["revision"] = revision;
                    body["houseUid"] = _houses.TryGetValue(room, out var old2) ? (string?)old2["houseUid"] : "uid-" + room;
                    body["updatedAt"] = "2026-12-02T20:00:00+08:00";
                    body["updatedBy"] = "pc端";
                    _houses[room] = body;
                    Write(ctx, 200, new JsonObject
                    {
                        ["ok"] = true,
                        ["results"] = new JsonArray(new JsonObject
                        {
                            ["ok"] = true, ["roomKey"] = room, ["revision"] = revision, ["house"] = body.DeepClone()
                        })
                    });
                }
                return;
            }
            if (method == "GET" && path.StartsWith("/api/house/houses/", StringComparison.Ordinal))
            {
                var room = path["/api/house/houses/".Length..].Trim('/');
                lock (_gate)
                {
                    if (!_houses.TryGetValue(room, out var house))
                    {
                        Write(ctx, 404, new JsonObject { ["ok"] = false, ["error"] = "not_found" });
                        return;
                    }
                    Write(ctx, 200, house.DeepClone().AsObject());
                }
                return;
            }
            if (path.StartsWith("/api/house/media/", StringComparison.Ordinal))
            {
                var rest = path["/api/house/media/".Length..].Trim('/');
                var parts = rest.Split('/', 2);
                if (parts.Length < 1 || parts[0].Length == 0) { Write(ctx, 404, new JsonObject { ["ok"] = false }); return; }
                var room = parts[0];
                var name = parts.Length == 2 ? parts[1] : "";
                if (method == "POST")
                {
                    var data = ReadBytes(ctx);
                    var headerName = Uri.UnescapeDataString(ctx.Request.Headers["X-File-Name"] ?? "");
                    if (headerName.Length > 0) name = headerName;
                    if (name.Length == 0) { Write(ctx, 400, new JsonObject { ["ok"] = false, ["error"] = "missing_name" }); return; }
                    lock (_gate) _media[(room, name)] = data;
                    var sha = Convert.ToHexString(SHA256.HashData(data)).ToLowerInvariant();
                    Write(ctx, 200, new JsonObject
                    {
                        ["ok"] = true, ["objectKey"] = $"houses/{room}/{name}", ["fileName"] = name,
                        ["kind"] = ctx.Request.Headers["X-Kind"] ?? "image", ["sha256"] = sha, ["deduplicated"] = false
                    });
                    return;
                }
                if (method == "GET")
                {
                    byte[]? data;
                    lock (_gate) _media.TryGetValue((room, name), out data);
                    if (data == null) { Write(ctx, 404, new JsonObject { ["ok"] = false }); return; }
                    WriteBytes(ctx, 200, data);
                    return;
                }
                if (method == "DELETE")
                {
                    ReadBytes(ctx);
                    lock (_gate) _media.Remove((room, name));
                    Write(ctx, 200, new JsonObject { ["ok"] = true, ["deleted"] = name });
                    return;
                }
            }
            Write(ctx, 404, new JsonObject { ["ok"] = false, ["error"] = "not_found" });
        }
        catch (Exception ex)
        {
            try { Write(ctx, 500, new JsonObject { ["ok"] = false, ["error"] = ex.Message }); } catch { }
        }
    }

    private static JsonObject ReadJson(HttpListenerContext ctx) =>
        JsonNode.Parse(Encoding.UTF8.GetString(ReadBytes(ctx)))?.AsObject() ?? new JsonObject();

    private static byte[] ReadBytes(HttpListenerContext ctx)
    {
        var length = ctx.Request.ContentLength64;
        if (length <= 0) return Array.Empty<byte>();
        var buffer = new byte[length];
        var offset = 0;
        while (offset < length)
        {
            var read = ctx.Request.InputStream.Read(buffer, offset, buffer.Length - offset);
            if (read <= 0) break;
            offset += read;
        }
        return offset == buffer.Length ? buffer : buffer[..offset];
    }

    private static void Write(HttpListenerContext ctx, int status, JsonObject body) =>
        WriteBytes(ctx, status, Encoding.UTF8.GetBytes(body.ToJsonString()));

    private static void WriteBytes(HttpListenerContext ctx, int status, byte[] body)
    {
        ctx.Response.StatusCode = status;
        ctx.Response.ContentType = "application/json; charset=utf-8";
        ctx.Response.ContentLength64 = body.Length;
        ctx.Response.OutputStream.Write(body);
        ctx.Response.Close();
    }

    public void Dispose()
    {
        _cts.Cancel();
        try { _listener.Stop(); } catch { }
        try { _listener.Close(); } catch { }
        try { _loop.Wait(1000); } catch { }
    }
}
