using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

public static class PendingMediaStore
{
    private static readonly object Gate = new();

    public static List<PendingMediaJob> Load()
    {
        lock (Gate)
        {
            try
            {
                if (!File.Exists(AppPaths.PendingMediaPath)) return new List<PendingMediaJob>();
                var list = JsonDefaults.Deserialize<List<PendingMediaJob>>(
                    File.ReadAllText(AppPaths.PendingMediaPath));
                return list ?? new List<PendingMediaJob>();
            }
            catch (Exception ex)
            {
                LogService.Error("读取待重试媒体失败", ex);
                return new List<PendingMediaJob>();
            }
        }
    }

    public static void Save(List<PendingMediaJob> jobs)
    {
        lock (Gate)
        {
            AppPaths.EnsureDirectories();
            var tmp = AppPaths.PendingMediaPath + ".tmp";
            File.WriteAllText(tmp, JsonDefaults.Serialize(jobs));
            File.Move(tmp, AppPaths.PendingMediaPath, overwrite: true);
        }
    }

    public static void Upsert(PendingMediaJob job)
    {
        var jobs = Load();
        jobs.RemoveAll(j => j.RoomKey == job.RoomKey);
        jobs.Add(job);
        Save(jobs);
    }

    public static void Remove(string roomKey)
    {
        var jobs = Load();
        jobs.RemoveAll(j => j.RoomKey == roomKey);
        Save(jobs);
    }

    public static int Count() => Load().Sum(j => j.FailedMedia.Count);
}

public static class PendingWriteStore
{
    private static readonly object Gate = new();

    public static List<PendingWrite> Load()
    {
        lock (Gate)
        {
            try
            {
                if (!File.Exists(AppPaths.PendingPath)) return new List<PendingWrite>();
                return JsonDefaults.Deserialize<List<PendingWrite>>(File.ReadAllText(AppPaths.PendingPath))
                       ?? new List<PendingWrite>();
            }
            catch (Exception ex)
            {
                LogService.Error("读取待补写日志失败", ex);
                return new List<PendingWrite>();
            }
        }
    }

    public static void Save(List<PendingWrite> items)
    {
        lock (Gate)
        {
            AppPaths.EnsureDirectories();
            var tmp = AppPaths.PendingPath + ".tmp";
            File.WriteAllText(tmp, JsonDefaults.Serialize(items));
            File.Move(tmp, AppPaths.PendingPath, overwrite: true);
        }
    }

    public static void AddLog(string op, string room, string detail)
    {
        var items = Load();
        items.Add(new PendingWrite
        {
            Kind = "log",
            Op = op,
            RoomKey = room,
            Detail = detail,
            CreatedAt = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss")
        });
        Save(items);
    }

}
