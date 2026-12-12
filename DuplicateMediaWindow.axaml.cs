using System.Diagnostics;
using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Media.Imaging;
using Avalonia.Threading;
using GongyuPcUploader.Services;

namespace GongyuPcUploader;

/// <summary>
/// 重复房源「提取照片视频」窗口（服务器版）。
/// 只做预览与标记：移除的媒体名记录在 RemovedMediaNames，用户回到主界面点「覆盖上传」时才真正删服务器媒体；
/// 直接关掉窗口就等于保持不动。
/// </summary>
public partial class DuplicateMediaWindow : Window
{
    private readonly AppSettings _settings;
    private readonly string _roomKey;
    private readonly List<DuplicateMediaVm> _all = new();
    private readonly List<DuplicateMediaVm> _visible = new();
    private readonly HashSet<string> _removed = new(StringComparer.Ordinal);

    public IReadOnlyList<string> RemovedMediaNames => _removed.ToList();

    public DuplicateMediaWindow() : this(SettingsService.Load(), "", Array.Empty<string>()) { }

    public DuplicateMediaWindow(AppSettings settings, string roomKey, IEnumerable<string> mediaNames)
    {
        InitializeComponent();
        _settings = settings.Copy();
        _roomKey = roomKey;
        RoomTitle.Text = roomKey;

        foreach (var name in mediaNames)
        {
            var isVideo = MediaNaming.IsVideoExtension(Path.GetExtension(name));
            _all.Add(new DuplicateMediaVm
            {
                FileName = name,
                IsVideo = isVideo,
                KindText = isVideo ? "视频" : "图片"
            });
        }
        _visible.AddRange(_all);
        Render();
        UpdateStatus();
        _ = LoadThumbnailsAsync();
    }

    private void Render()
    {
        MediaGrid.ItemsSource = null;
        MediaGrid.ItemsSource = _visible.ToList();
    }

    private void UpdateStatus()
    {
        StatusText.Text = _removed.Count == 0
            ? $"共 {_visible.Count} 个媒体；点「移除」标记要删除的，直接关闭窗口则保持不动"
            : $"已标记移除 {_removed.Count} 个；回主界面点「覆盖上传」才会从服务器删除";
    }

    private async Task LoadThumbnailsAsync()
    {
        using var client = new ServerHouseClient(_settings);
        using var gate = new SemaphoreSlim(4);
        var tasks = _all.Select(async vm =>
        {
            await gate.WaitAsync();
            try
            {
                // 新服务器没有视频首帧接口；视频保持占位，图片直接读原图缩略。
                if (vm.IsVideo) return;
                var bytes = await client.GetMediaBytesAsync(_roomKey, vm.FileName);
                if (bytes == null || bytes.Length == 0) return;
                await Dispatcher.UIThread.InvokeAsync(() =>
                {
                    try
                    {
                        vm.Thumbnail = new Bitmap(new MemoryStream(bytes));
                        Render();
                    }
                    catch
                    {
                        // 缩略图解码失败不影响预览列表与删除操作。
                    }
                });
            }
            catch
            {
                // 单张读取失败静默跳过。
            }
            finally
            {
                gate.Release();
            }
        }).ToList();
        await Task.WhenAll(tasks);
    }

    private void Remove_Click(object? sender, RoutedEventArgs e)
    {
        if (sender is not Button button || button.DataContext is not DuplicateMediaVm vm) return;
        if (!_visible.Remove(vm)) return;
        _removed.Add(vm.FileName);
        Render();
        UpdateStatus();
    }

    private void Undo_Click(object? sender, RoutedEventArgs e)
    {
        _removed.Clear();
        _visible.Clear();
        _visible.AddRange(_all);
        Render();
        UpdateStatus();
    }

    private async void Open_Click(object? sender, RoutedEventArgs e)
    {
        if (sender is not Button button || button.DataContext is not DuplicateMediaVm vm) return;
        try
        {
            StatusText.Text = "正在从服务器下载 " + vm.FileName + "…";
            using var client = new ServerHouseClient(_settings);
            var bytes = await client.GetMediaBytesAsync(_roomKey, vm.FileName);
            if (bytes == null || bytes.Length == 0)
            {
                StatusText.Text = "服务器没有这个媒体：" + vm.FileName;
                return;
            }
            var dir = Path.Combine(AppPaths.StageRoot, "preview", _roomKey);
            Directory.CreateDirectory(dir);
            var path = Path.Combine(dir, vm.FileName);
            await File.WriteAllBytesAsync(path, bytes);
            Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
            StatusText.Text = "已用系统默认程序打开 " + vm.FileName;
        }
        catch (Exception ex)
        {
            StatusText.Text = "打开失败：" + ex.Message;
        }
    }

    private void Done_Click(object? sender, RoutedEventArgs e) => Close();

    protected override void OnClosed(EventArgs e)
    {
        foreach (var vm in _all) vm.Dispose();
        base.OnClosed(e);
    }
}

public sealed class DuplicateMediaVm : IDisposable
{
    public string FileName { get; init; } = "";
    public string KindText { get; init; } = "";
    public bool IsVideo { get; init; }
    public Bitmap? Thumbnail { get; set; }
    public bool HasThumbnail => Thumbnail != null;
    public bool NoThumbnail => Thumbnail == null;
    public void Dispose() => Thumbnail?.Dispose();
}
