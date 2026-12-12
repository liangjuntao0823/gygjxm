using System.Collections.ObjectModel;
using System.ComponentModel;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Input.Platform;
using Avalonia.Interactivity;
using Avalonia.Media;
using Avalonia.Media.Imaging;
using Avalonia.Platform.Storage;
using Avalonia.Threading;
using GongyuPcUploader.Models;
using GongyuPcUploader.Services;

namespace GongyuPcUploader;

public partial class MainWindow : Window
{
    private static readonly HashSet<string> ImageExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".avif"
    };

    private static readonly HashSet<string> VideoExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".mov", ".mp4", ".m4v", ".avi", ".mkv", ".3gp", ".wmv", ".flv"
    };

    private readonly ObservableCollection<MediaItemVm> _media = new();
    private readonly List<LogItemVm> _allLogs = new();
    private readonly DispatcherTimer _toastTimer;
    private DispatcherTimer? _roomCheckTimer;
    private readonly SemaphoreSlim _thumbGate = new(1, 1);
    private AppSettings _settings;
    private CancellationTokenSource? _uploadCts;
    private bool _busy;
    private bool _refreshingLogs;
    private CloudHouseRecord? _duplicateRecord;
    private ClipboardHouseResult? _pasteResult;
    /// <summary>v1.2.2：在「提取照片视频」窗口里标记移除的旧媒体名（只在点上传时真正删云端）。</summary>
    private List<string> _dupRemovedMedia = new();
    /// <summary>v1.2.2：当前云端索引缓存，新增一套后本地 +1 立即刷新左下角统计。</summary>
    private CloudHouseIndex? _cloudIndex;
    private int _roomCheckSeq;
    private FfmpegService? _thumbFfmpeg;
    private const int MaxLogRows = 150;

    public MainWindow()
    {
        InitializeComponent();
        _settings = SettingsService.Load();

        MediaList.ItemsSource = _media;
        ThumbList.ItemsSource = _media;
        // LogsList 的 ItemsSource 只在 ApplyLogFilter 里赋「当时的快照」。
        // 不能直接绑 _allLogs：刷新时 Clear() 不会通知 Avalonia，控件仍持有旧容器，
        // 下次切换 ItemsSource 时 PanelContainerGenerator 会按旧索引读空列表而越界。

        _toastTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(4) };
        _toastTimer.Tick += (_, _) =>
        {
            _toastTimer.Stop();
            Toast.IsVisible = false;
        };

        _roomCheckTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(550) };
        _roomCheckTimer.Tick += RoomCheckTimer_Tick;

        Opened += OnOpened;
        Closing += OnClosing;
        RefreshPendingBar();
        UpdateConnectionStatus();
        UpdateMediaSummary();
    }

    private async void OnOpened(object? sender, EventArgs e)
    {
        _ = LoadCloudIndexAsync();
        await Task.CompletedTask;
    }

    private void OnClosing(object? sender, WindowClosingEventArgs e)
    {
        _uploadCts?.Cancel();
        _roomCheckTimer?.Stop();
        foreach (var item in _media) item.Dispose();
        try { Directory.Delete(Path.Combine(AppPaths.StageRoot, "thumbs"), true); } catch { }
    }

    private void NavUpload_Click(object? sender, RoutedEventArgs e)
    {
        UploadPage.IsVisible = true;
        LogsPage.IsVisible = false;
        PageTitle.Text = "新增房源";
        PageSubtitle.Text = "录入房源信息，媒体按手机端规格处理后同步到服务器";
        NavUpload.Classes.Add("active");
        NavLogs.Classes.Remove("active");
    }

    private async void NavLogs_Click(object? sender, RoutedEventArgs e)
    {
        UploadPage.IsVisible = false;
        LogsPage.IsVisible = true;
        PageTitle.Text = "服务器操作日志";
        PageSubtitle.Text = "与手机端同一份服务器日志，操作者统一显示为 pc端";
        NavLogs.Classes.Add("active");
        NavUpload.Classes.Remove("active");
        await RefreshLogsAsync();
    }

    private async void ChooseMedia_Click(object? sender, RoutedEventArgs e)
    {
        if (_busy) return;
        var picker = await StorageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
        {
            Title = "选择房源图片或视频",
            AllowMultiple = true,
            FileTypeFilter = new[]
            {
                new FilePickerFileType("图片和视频")
                {
                    Patterns = ImageExtensions.Concat(VideoExtensions).Select(x => "*" + x).ToArray()
                }
            }
        });

        foreach (var file in picker)
        {
            var path = file.Path.LocalPath;
            AddMedia(path);
        }
    }

    private void DropZone_DragOver(object? sender, DragEventArgs e)
    {
        e.DragEffects = DragDropEffects.Copy;
        e.Handled = true;
    }

    private void DropZone_Drop(object? sender, DragEventArgs e)
    {
        var files = e.DataTransfer.TryGetFiles();
        if (files != null)
        {
            foreach (var file in files)
                AddMedia(file.Path.LocalPath);
        }
        e.Handled = true;
    }

    private void AddMedia(string path)
    {
        if (_busy || string.IsNullOrWhiteSpace(path)) return;
        if (!File.Exists(path))
        {
            ShowToast("文件不存在：" + Path.GetFileName(path));
            return;
        }
        if (_media.Any(x => string.Equals(x.SourcePath, path, StringComparison.OrdinalIgnoreCase)))
            return;

        var ext = Path.GetExtension(path);
        MediaKind kind;
        if (ImageExtensions.Contains(ext)) kind = MediaKind.Image;
        else if (VideoExtensions.Contains(ext)) kind = MediaKind.Video;
        else
        {
            ShowToast("不支持的格式：" + (ext.Length == 0 ? "未知文件" : ext));
            return;
        }

        if (_media.Count >= 50)
        {
            ShowToast("一次最多添加 50 个媒体");
            return;
        }

        var info = new FileInfo(path);
        var vm = new MediaItemVm
        {
            SourcePath = path,
            FileName = info.Name,
            Kind = kind,
            Size = info.Length,
            Thumbnail = kind == MediaKind.Image ? TryLoadThumbnail(path) : null
        };
        _media.Add(vm);
        UpdateMediaSummary();
        if (kind == MediaKind.Video) _ = LoadVideoThumbnailAsync(vm, path);
    }

    private static Bitmap? TryLoadThumbnail(string path)
    {
        try
        {
            return new Bitmap(path);
        }
        catch
        {
            return null;
        }
    }

    private void RemoveMedia_Click(object? sender, RoutedEventArgs e)
    {
        if (_busy) return;
        if ((sender as Button)?.DataContext is not MediaItemVm vm) return;
        _media.Remove(vm);
        vm.Dispose();
        UpdateMediaSummary();
    }

    private void UpdateMediaSummary()
    {
        var images = _media.Count(x => x.Kind == MediaKind.Image);
        var videos = _media.Count(x => x.Kind == MediaKind.Video);
        MediaSummaryText.Text = $"图片 {images} 个 · 视频 {videos} 个";
        MediaCountChip.Text = $"{_media.Count} 个";
        var hasMedia = _media.Count > 0;
        ThumbScroll.IsVisible = hasMedia;
        DropZoneEmpty.IsVisible = !hasMedia;
        EmptyMediaHint.IsVisible = !hasMedia;
    }

    /// <summary>视频用 ffmpeg 抽首帧做缩略图，规则与手机端首帧缩略图一致（0.1s 处取帧）。</summary>
    private async Task LoadVideoThumbnailAsync(MediaItemVm vm, string sourcePath)
    {
        try
        {
            await _thumbGate.WaitAsync();
            try
            {
                _thumbFfmpeg ??= await Task.Run(() => new FfmpegService());
                var dir = Path.Combine(AppPaths.StageRoot, "thumbs");
                Directory.CreateDirectory(dir);
                var target = Path.Combine(dir, Guid.NewGuid().ToString("N") + ".png");
                var png = await Task.Run(() => _thumbFfmpeg.MakeThumbnailPngAsync(sourcePath, target));
                if (png == null) return;

                await Dispatcher.UIThread.InvokeAsync(() =>
                {
                    if (!_media.Contains(vm)) return;
                    vm.Thumbnail = TryLoadThumbnail(png);
                });
            }
            finally
            {
                _thumbGate.Release();
            }
        }
        catch (Exception ex)
        {
            LogService.Warn("生成视频首帧失败：" + ex.Message);
        }
    }

    private async void Upload_Click(object? sender, RoutedEventArgs e)
    {
        if (_busy) return;
        if (!_settings.IsCloudConfigured)
        {
            ShowResult(false, "请先连接服务器", "请在设置里填写服务器授权码并点「连接并保存」，再上传房源。");
            ShowToast("请先完成服务器设置");
            return;
        }
        var roomText = (RoomBox.Text ?? "").Trim();
        if (roomText.Length == 0)
        {
            ShowResult(false, "请填写房号", "房号必须带 1- 或 2- 前缀，例如 1-2334上。");
            RoomBox.Focus();
            return;
        }

        ParsedRoom parsed;
        try
        {
            parsed = RoomKeyParser.Parse(roomText);
        }
        catch (RoomKeyParseException ex)
        {
            ShowResult(false, "房号格式不正确", ex.Message);
            RoomBox.Focus();
            return;
        }

        var request = new UploadRequest
        {
            RoomInput = roomText,
            Landlord = LandlordBox.Text ?? "",
            Layout = LayoutBox.Text ?? "",
            PriceText = PriceBox.Text ?? "",
            Password = PasswordBox.Text ?? "",
            Remark = RemarkBox.Text ?? "",
            Status = StatusCombo.SelectedIndex == 1 ? "rented" : "available",
            Compress = CompressCheck.IsChecked == true,
            Media = _media.Select(x => new MediaSource
            {
                SourcePath = x.SourcePath,
                FileName = x.FileName,
                Kind = x.Kind,
                Size = x.Size
            }).ToList(),
            // v1.2.2：房号已存在时按「更新媒体」处理——新媒体并入旧账本，标记移除的旧媒体在写账本前删除。
            ReplaceExisting = _duplicateRecord != null,
            RemoveMediaNames = _duplicateRecord == null ? new List<string>() : _dupRemovedMedia.ToList()
        };

        _uploadCts = new CancellationTokenSource();
        SetBusy(true);
        ProgressBar.Value = 0;
        ProgressPercent.Text = "0%";
        ProgressStage.Text = "开始上传";
        ProgressDetail.Text = parsed.RoomKey;
        ResultBanner.IsVisible = false;

        try
        {
            using var service = new ServerHouseUploadService(_settings);
            var progress = new Progress<UploadProgress>(UpdateProgress);
            var result = await service.UploadAsync(request, progress, _uploadCts.Token);

            if (result.Success && result.FailedMediaCount == 0)
            {
                NoteUploadedToIndex(result.RoomKey, request.Landlord, request.Layout);
                ShowResult(true, "上传成功", result.Message + (result.Warning == null ? "" : "\n" + result.Warning));
                ShowToast($"{result.RoomKey} 已同步到服务器");
                ResetForm();
            }
            else if (result.Success)
            {
                NoteUploadedToIndex(result.RoomKey, request.Landlord, request.Layout);
                ShowResult(false, "房源已保存，媒体待重试", result.Message + "\n" + (result.Warning ?? ""));
                ShowToast("已写入服务器，失败媒体可在顶部提示条重试");
                ResetForm();
            }
            else
            {
                ShowResult(false, "上传未完成", result.Message + "\n" + (result.Warning ?? ""));
            }
        }
        catch (DuplicateRoomException ex)
        {
            // v1.2.2：即使实时查重还没触发（手速快/防抖未到），上传撞到重复也要立刻给出
            // 「提取照片视频」和「覆盖上传」，让用户能直接更新媒体，而不是只看到一句报错。
            ApplyDuplicateHint(ex.Record);
            var when = ex.Record.UpdatedAt > 0 ? AppleTime.Format(ex.Record.UpdatedAt) : "";
            var mediaCount = ex.Record.MediaNames?.Count ?? 0;
            ShowResult(false, "该房源已存在",
                $"{ex.Record.RoomKey} 已由 {ex.Record.UpdatedBy} 收录" +
                (when.Length > 0 ? $"，更新时间 {when}" : "") +
                $"；服务器现有 {mediaCount} 个媒体。\n可点「提取照片视频」预览并标记要删除的旧媒体，再点「覆盖上传」更新；不点则保持不动。");
            ShowToast("该房号已存在，可提取媒体后覆盖上传");
        }
        catch (OperationCanceledException)
        {
            ShowResult(false, "上传已取消", "已取消本次上传，并已清理本次上传的媒体；可刷新服务器日志核对。");
            ShowToast("已取消上传");
        }
        catch (UploadException ex)
        {
            ShowResult(false, "上传失败", ex.Message);
            ShowToast("上传失败：" + ex.Message);
        }
        catch (Exception ex)
        {
            LogService.Error("上传异常", ex);
            ShowResult(false, "上传失败", ex.Message);
            ShowToast("上传失败，请查看日志");
        }
        finally
        {
            SetBusy(false);
            _uploadCts?.Dispose();
            _uploadCts = null;
            RefreshPendingBar();
        }
    }

    private void UpdateProgress(UploadProgress p)
    {
        ProgressBar.Value = Math.Clamp(p.Percent, 0, 100);
        ProgressPercent.Text = $"{Math.Round(p.Percent)}%";
        ProgressStage.Text = p.Stage;
        ProgressDetail.Text = p.Detail;
    }

    private void CancelUpload_Click(object? sender, RoutedEventArgs e)
    {
        _uploadCts?.Cancel();
        ProgressStage.Text = "正在取消…";
        ProgressDetail.Text = "等待当前媒体处理结束";
    }

    private void SetBusy(bool busy)
    {
        _busy = busy;
        UploadButton.IsEnabled = !busy;
        ChooseMediaButton.IsEnabled = !busy;
        CancelButton.IsVisible = busy;
        RoomBox.IsEnabled = !busy;
        LandlordBox.IsEnabled = !busy;
        LayoutBox.IsEnabled = !busy;
        PriceBox.IsEnabled = !busy;
        PasswordBox.IsEnabled = !busy;
        RemarkBox.IsEnabled = !busy;
        StatusCombo.IsEnabled = !busy;
        CompressCheck.IsEnabled = !busy;
        RetryPendingButton.IsEnabled = !busy;
    }

    // ===== 从剪贴板识别（规则与 iOS「从剪贴板导入房源」一致，纯本地解析）=====

    /// <summary>剪贴板里是文件或位图（微信复制的图片/视频）时，落成本地文件加进上传列表</summary>
    private async Task<int> ImportClipboardMediaAsync(IClipboard clipboard)
    {
        var added = 0;
        try
        {
            var items = await clipboard.TryGetFilesAsync();
            if (items != null)
            {
                foreach (var item in items)
                {
                    var path = item.TryGetLocalPath();
                    if (string.IsNullOrEmpty(path)) continue;
                    var ext = Path.GetExtension(path);
                    if (!ImageExtensions.Contains(ext) && !VideoExtensions.Contains(ext)) continue;
                    AddMedia(path);
                    added++;
                }
            }
            if (added > 0) return added;

            using var bitmap = await clipboard.TryGetBitmapAsync();
            if (bitmap != null)
            {
                var dir = Path.Combine(AppPaths.StageRoot, "paste");
                Directory.CreateDirectory(dir);
                var file = Path.Combine(dir, $"剪贴板-{DateTime.Now:yyyyMMdd-HHmmss}.png");
                bitmap.Save(file, new PngBitmapEncoderOptions());
                AddMedia(file);
                added++;
            }
        }
        catch
        {
            // 剪贴板格式不支持时，退回到文字提示
        }
        return added;
    }

    // ===== 媒体区粘贴：Ctrl+V 或「粘贴剪贴板」按钮 =====

    private bool _pastingMedia;

    private async void PasteMedia_Click(object? sender, RoutedEventArgs e) => await PasteClipboardMediaAsync();

    private async void Window_KeyDown(object? sender, KeyEventArgs e)
    {
        if (e.Key != Key.V || (e.KeyModifiers & KeyModifiers.Control) == 0) return;
        // 焦点在输入框时交给输入框自己粘贴，不抢。
        if (FocusManager?.GetFocusedElement() is TextBox) return;
        e.Handled = true;
        await PasteClipboardMediaAsync();
    }

    private async Task PasteClipboardMediaAsync()
    {
        if (_pastingMedia) return;
        var clipboard = TopLevel.GetTopLevel(this)?.Clipboard;
        if (clipboard == null)
        {
            ShowToast("当前环境读不到剪贴板");
            return;
        }

        _pastingMedia = true;
        try
        {
            var added = await ImportClipboardMediaAsync(clipboard);
            ShowToast(added > 0
                ? $"已从剪贴板加入 {added} 个媒体文件"
                : "剪贴板里没有图片或视频，先在微信里复制图片再按 Ctrl+V");
        }
        finally
        {
            _pastingMedia = false;
        }
    }

    private async void PasteImport_Click(object? sender, RoutedEventArgs e)
    {
        var clipboard = TopLevel.GetTopLevel(this)?.Clipboard;
        if (clipboard == null)
        {
            ShowPasteTip("当前环境读不到剪贴板", false);
            return;
        }

        string? text;
        try
        {
            text = await clipboard.TryGetTextAsync();
        }
        catch (Exception ex)
        {
            ShowPasteTip("读取剪贴板失败：" + ex.Message, false);
            return;
        }

        var fallbackTower = (RoomBox.Text ?? "").TrimStart().StartsWith("2-") ? 2 : 1;
        var result = ClipboardHouseParser.Parse(text, fallbackTower);
        if (!result.IsMeaningful)
        {
            // 剪贴板里是文件/图片（微信里复制的图片或视频）时，直接加入上传列表
            var added = await ImportClipboardMediaAsync(clipboard);
            if (added > 0)
            {
                PasteCard.IsVisible = false;
                ShowToast($"已从剪贴板加入 {added} 个媒体文件");
                return;
            }
            _pasteResult = null;
            ShowPasteTip("剪贴板里没识别到房源信息（要含房号或租金），也没有图片/视频文件", false);
            return;
        }

        _pasteResult = result;
        PasteCard.IsVisible = true;
        PasteResultText.Text = "识别到：" + result.Describe()
            + "。只填空白项，不会覆盖你已经填的内容。";
        PasteSkipText.IsVisible = false;
        PasteApplyButton.IsVisible = true;
        PasteCancelButton.Content = "取消";
    }

    private void PasteApply_Click(object? sender, RoutedEventArgs e)
    {
        if (_pasteResult is not { } r) return;

        var skipped = new List<string>();
        var filled = 0;
        void Fill(string label, Func<string?> current, Action<string> set, string? value)
        {
            if (string.IsNullOrEmpty(value)) return;
            if (!string.IsNullOrWhiteSpace(current())) { skipped.Add(label); return; }
            set(value);
            filled++;
        }

        Fill("房号", () => RoomBox.Text, v => RoomBox.Text = v, r.RoomNo);
        Fill("户型", () => LayoutBox.Text, v => LayoutBox.Text = v, r.Layout);
        Fill("房东", () => LandlordBox.Text, v => LandlordBox.Text = v, r.Landlord);
        Fill("租金", () => PriceBox.Text, v => PriceBox.Text = v, r.Price?.ToString());
        Fill("密码", () => PasswordBox.Text, v => PasswordBox.Text = v, r.Password);
        Fill("备注", () => RemarkBox.Text, v => RemarkBox.Text = v, r.Remark);
        if (r.Status == "rented") StatusCombo.SelectedIndex = 1;
        else if (r.Status == "available") StatusCombo.SelectedIndex = 0;

        PasteCard.IsVisible = false;
        _pasteResult = null;
        var msg = $"已填入 {filled} 项空白内容";
        if (skipped.Count > 0) msg += "；保留了你已填的：" + string.Join("、", skipped);
        ShowToast(msg);
    }

    private void PasteCancel_Click(object? sender, RoutedEventArgs e)
    {
        PasteCard.IsVisible = false;
        _pasteResult = null;
    }

    private void ShowPasteTip(string message, bool canApply)
    {
        PasteCard.IsVisible = true;
        PasteResultText.Text = message;
        PasteSkipText.IsVisible = false;
        PasteApplyButton.IsVisible = canApply;
        PasteCancelButton.Content = canApply ? "取消" : "关闭";
    }

    private void ResetForm()
    {
        RoomBox.Text = "";
        LandlordBox.Text = "";
        LayoutBox.Text = "";
        PriceBox.Text = "";
        PasswordBox.Text = "";
        RemarkBox.Text = "";
        StatusCombo.SelectedIndex = 0;
        CompressCheck.IsChecked = true;
        foreach (var item in _media) item.Dispose();
        _media.Clear();
        UpdateMediaSummary();
        ResetDuplicateState();
        RoomBox.Focus();
    }

    /// <summary>v1.2.2 一键清空：剪贴板连续录入时，录过的房不用再逐个框删除。</summary>
    private void ClearForm_Click(object? sender, RoutedEventArgs e)
    {
        ResetForm();
        ResultBanner.IsVisible = false;
        PasteCard.IsVisible = false;
        _pasteResult = null;
        ShowToast("已清空房源信息和媒体");
    }

    private void ShowResult(bool success, string title, string message)
    {
        ResultBanner.IsVisible = true;
        ResultTitle.Text = title;
        ResultText.Text = message;
        if (success)
        {
            ResultBanner.Background = Brush("#EDF8F3");
            ResultBanner.BorderBrush = Brush("#B9E2D2");
            ResultIcon.Background = Brush("#1F8A70");
            ResultIconText.Text = "✓";
            ResultTitle.Foreground = Brush("#176B56");
        }
        else
        {
            ResultBanner.Background = Brush("#FFF4F1");
            ResultBanner.BorderBrush = Brush("#F0C7BE");
            ResultIcon.Background = Brush("#C9685A");
            ResultIconText.Text = "!";
            ResultTitle.Foreground = Brush("#A64236");
        }
    }

    private void DismissResult_Click(object? sender, RoutedEventArgs e) => ResultBanner.IsVisible = false;

    private void ShowToast(string message)
    {
        ToastText.Text = message;
        Toast.IsVisible = true;
        _toastTimer.Stop();
        _toastTimer.Start();
    }

    private void RoomBox_TextChanged(object? sender, TextChangedEventArgs e)
    {
        if (_roomCheckTimer == null) return; // XAML 初始化阶段可能先触发
        _roomCheckTimer.Stop();
        ResetDuplicateState();
        if ((RoomBox.Text ?? "").Trim().Length == 0) return;
        _roomCheckTimer.Start();
    }

    private async void RoomCheckTimer_Tick(object? sender, EventArgs e)
    {
        _roomCheckTimer?.Stop();
        var text = (RoomBox.Text ?? "").Trim();
        ParsedRoom room;
        try { room = RoomKeyParser.Parse(text); }
        catch { return; }

        var seq = ++_roomCheckSeq;
        try
        {
            using var client = new ServerHouseClient(_settings);
            var dup = await client.GetHouseAsync(room.RoomKey);
            if (seq != _roomCheckSeq) return;
            ApplyDuplicateHint(dup);
        }
        catch (Exception ex)
        {
            // 实时查重失败不打断录入，上传前仍会再做一次强校验。
            LogService.Warn("房号实时查重失败：" + ex.Message);
        }
    }

    /// <summary>清掉「重复房源」相关状态：提示、提取按钮、待移除媒体、上传按钮文案。</summary>
    private void ResetDuplicateState()
    {
        _duplicateRecord = null;
        _dupRemovedMedia.Clear();
        DuplicateHint.IsVisible = false;
        DuplicateMediaHint.IsVisible = false;
        ExtractDuplicateMediaButton.IsVisible = false;
        UploadButton.Content = "开始上传";
    }

    private void ApplyDuplicateHint(CloudHouseRecord? dup)
    {
        if (dup == null)
        {
            ResetDuplicateState();
            return;
        }

        _duplicateRecord = dup;
        _dupRemovedMedia.Clear();
        var layout = string.IsNullOrWhiteSpace(dup.Layout) ? "户型未填" : dup.Layout;
        var status = dup.Status == "rented" ? "已出租" : "待租";
        var landlord = string.IsNullOrWhiteSpace(dup.Landlord) ? "房东未填" : "房东 " + dup.Landlord;
        var when = dup.UpdatedAt > 0 ? " · " + AppleTime.Format(dup.UpdatedAt) : "";
        DuplicateHint.Text = $"该房号已收录：{dup.RoomKey}（{layout}，{status}，{landlord}）{when}\n不会重复收录；上传将按「更新媒体」处理";
        DuplicateHint.IsVisible = true;

        var mediaCount = dup.MediaNames?.Count ?? 0;
        ExtractDuplicateMediaButton.IsVisible = mediaCount > 0;
        UploadButton.Content = "覆盖上传";
        DuplicateMediaHint.IsVisible = true;
        DuplicateMediaHint.Text = mediaCount > 0
            ? $"服务器已有 {mediaCount} 个照片/视频：可点「提取照片视频」预览并标记要删除的，再决定是否上传新的。"
            : "该房源服务器没有照片视频，可直接选择新媒体后点「覆盖上传」。";
    }

    /// <summary>v1.2.2：把重复房源的云端照片/视频拉下来预览，标记删除后由用户自己决定是否覆盖上传。</summary>
    private async void ExtractDuplicate_Click(object? sender, RoutedEventArgs e)
    {
        if (_duplicateRecord == null) return;
        var names = _duplicateRecord.MediaNames ?? new List<string>();
        if (names.Count == 0)
        {
            DuplicateMediaHint.Text = "该房源服务器没有照片视频，可直接选择新媒体后点「覆盖上传」。";
            return;
        }

        ExtractDuplicateMediaButton.IsEnabled = false;
        try
        {
            var win = new DuplicateMediaWindow(_settings, _duplicateRecord.RoomKey, names);
            await win.ShowDialog(this);
            _dupRemovedMedia = win.RemovedMediaNames.ToList();
            if (_dupRemovedMedia.Count > 0)
            {
                DuplicateMediaHint.Text =
                    $"已标记移除 {_dupRemovedMedia.Count} 个旧媒体；点「覆盖上传」时才会从服务器删除，直接关闭窗口则保持不动。";
            }
            else
            {
                DuplicateMediaHint.Text = $"服务器 {names.Count} 个照片/视频均保留，可继续上传新媒体（会追加，不会覆盖）。";
            }
        }
        catch (Exception ex)
        {
            ShowToast("提取重复房源媒体失败：" + ex.Message);
        }
        finally
        {
            ExtractDuplicateMediaButton.IsEnabled = true;
        }
    }

    private async Task LoadCloudIndexAsync()
    {
        try
        {
            var cached = CloudHouseIndexService.LoadCache();
            if (cached != null) ApplyCloudIndex(cached, "缓存");

            using var client = new ServerHouseClient(_settings);
            var index = await CloudHouseIndexService.RefreshAsync(client);
            await Dispatcher.UIThread.InvokeAsync(() => ApplyCloudIndex(index, "服务器"));
        }
        catch (Exception ex)
        {
            LogService.Warn("加载服务器房源索引失败：" + ex.Message);
            await Dispatcher.UIThread.InvokeAsync(() =>
            {
                SidebarIndex.Text = "房源候选加载失败（不影响上传）";
            });
        }
    }

    private void ApplyCloudIndex(CloudHouseIndex index, string source)
    {
        _cloudIndex = index;
        var landlordText = LandlordBox.Text;
        var layoutText = LayoutBox.Text;
        LandlordBox.ItemsSource = index.Landlords;
        LayoutBox.ItemsSource = index.Layouts;
        LandlordBox.Text = landlordText;
        LayoutBox.Text = layoutText;
        SidebarIndex.Text = $"服务器 {index.RoomCount} 套房 · {index.Landlords.Count} 个房东 / {index.Layouts.Count} 个户型（{source}）";
    }

    /// <summary>v1.2.2：新增一套后立即把左下角统计刷新（之前要关掉 app 重开才更新）。</summary>
    private void NoteUploadedToIndex(string roomKey, string landlord, string layout)
    {
        var index = _cloudIndex;
        if (index == null)
        {
            // 索引还没加载好：至少先把文本改成确定口径，等下次 LoadCloudIndexAsync 校准。
            SidebarIndex.Text = "服务器房源索引刷新中…";
            _ = LoadCloudIndexAsync();
            return;
        }
        if (!index.RoomKeys.Contains(roomKey, StringComparer.Ordinal))
            index.RoomKeys.Add(roomKey);
        index.RoomCount = Math.Max(index.RoomCount, index.RoomKeys.Count);

        var keeper = (landlord ?? "").Trim();
        if (keeper.Length > 0 && !index.Landlords.Contains(keeper, StringComparer.Ordinal))
            index.Landlords.Insert(0, keeper);
        var layoutText = (layout ?? "").Trim();
        if (layoutText.Length > 0 && !index.Layouts.Contains(layoutText, StringComparer.Ordinal))
            index.Layouts.Insert(0, layoutText);

        ApplyCloudIndex(index, "已更新");
    }

    private void RefreshPendingBar()
    {
        var jobs = PendingMediaStore.Load();
        var count = jobs.Sum(x => x.FailedMedia.Count);
        if (count == 0)
        {
            PendingBar.IsVisible = false;
            return;
        }
        PendingBar.IsVisible = true;
        PendingTitle.Text = $"待重试媒体：{count} 个";
        var rooms = string.Join("、", jobs.Select(x => x.RoomKey).Take(3));
        PendingDetail.Text = $"{jobs.Count} 套房源：{rooms}" + (jobs.Count > 3 ? " 等" : "");
    }

    private async void RetryPending_Click(object? sender, RoutedEventArgs e)
    {
        if (_busy) return;
        if (!_settings.IsCloudConfigured)
        {
            ShowResult(false, "请先连接服务器", "请在设置里填写服务器授权码并点「连接并保存」，再补传媒体。");
            ShowToast("请先完成服务器设置");
            return;
        }
        var jobs = PendingMediaStore.Load();
        if (jobs.Count == 0)
        {
            RefreshPendingBar();
            return;
        }

        SetBusy(true);
        ResultBanner.IsVisible = false;
        var totalRetried = 0;
        var remaining = 0;
        try
        {
            foreach (var job in jobs)
            {
                using var service = new ServerHouseUploadService(_settings);
                var progress = new Progress<UploadProgress>(UpdateProgress);
                var before = job.FailedMedia.Count;
                var result = await service.RetryPendingAsync(job, progress);
                totalRetried += Math.Max(0, before - result.FailedMediaCount);
                remaining += result.FailedMediaCount;
            }

            if (remaining == 0)
            {
                ShowResult(true, "补传完成", $"{totalRetried} 个媒体已补传，服务器房源与索引已更新。");
                ShowToast("待重试媒体已全部补传");
            }
            else
            {
                ShowResult(false, "还有媒体未补传", $"本次补传成功 {totalRetried} 个，仍有 {remaining} 个待重试。");
            }
        }
        catch (Exception ex)
        {
            LogService.Error("补传媒体失败", ex);
            ShowResult(false, "补传失败", ex.Message);
        }
        finally
        {
            SetBusy(false);
            RefreshPendingBar();
        }
    }

    private void DismissPending_Click(object? sender, RoutedEventArgs e) => PendingBar.IsVisible = false;

    private async void RefreshLogs_Click(object? sender, RoutedEventArgs e) => await RefreshLogsAsync();

    private async Task RefreshLogsAsync()
    {
        if (_refreshingLogs) return;
        _refreshingLogs = true;
        LogsSubtitle.Text = "正在读取服务器操作日志…";
        LogsEmpty.IsVisible = false;
        try
        {
            using var client = new ServerHouseClient(_settings);
            var records = await client.FetchOpsAsync();
            var ordered = records
                .OrderByDescending(r => r.Time, StringComparer.Ordinal)
                .Take(MaxLogRows)
                .Select(LogItemVm.From)
                .ToList();

            // 先断开旧视图：旧 ItemsSource（上一轮的 filtered 快照）此时长度与已生成容器一致，
            // 解绑能安全回收容器。若先清空 _allLogs 再切源，控件会按旧索引读空列表而越界。
            LogsList.ItemsSource = null;
            _allLogs.Clear();
            _allLogs.AddRange(ordered);
            ApplyLogFilter();

            LogsSubtitle.Text = records.Count > ordered.Count
                ? $"共 {records.Count} 条 · 显示最近 {ordered.Count} 条 · 刷新 {DateTime.Now:HH:mm}"
                : $"共 {records.Count} 条 · 最近刷新 {DateTime.Now:HH:mm}";
        }
        catch (Exception ex)
        {
            LogService.Warn("读取服务器日志失败：" + ex.Message);
            LogsSubtitle.Text = "读取失败：" + ex.Message;
            LogsEmpty.Text = "读取失败：" + ex.Message;
            LogsEmpty.IsVisible = _allLogs.Count == 0;
            ShowToast("读取服务器日志失败");
        }
        finally
        {
            _refreshingLogs = false;
        }
    }

    private void LogSearch_TextChanged(object? sender, TextChangedEventArgs e) => ApplyLogFilter();

    private void ApplyLogFilter()
    {
        var keyword = (LogSearch.Text ?? "").Trim();
        var filtered = keyword.Length == 0
            ? _allLogs.ToList()
            : _allLogs.Where(x => x.SearchText.Contains(keyword, StringComparison.OrdinalIgnoreCase)).ToList();

        // 必须赋一个新的列表实例：_allLogs 是普通 List，重新赋回同一实例不会触发界面刷新，
        // 这正是之前「云端日志一屏空白」的根因（接口有 300 条数据但列表从不重绘）。
        LogsList.ItemsSource = filtered;
        LogsEmpty.IsVisible = filtered.Count == 0;
        LogsEmpty.Text = keyword.Length > 0
            ? "没有匹配的日志"
            : (_allLogs.Count == 0 ? "还没有服务器操作日志" : "没有匹配的日志");

        if (keyword.Length > 0)
            LogsSubtitle.Text = $"筛选 {filtered.Count} / {_allLogs.Count} 条";
    }

    private async void Settings_Click(object? sender, RoutedEventArgs e)
    {
        var dialog = new SettingsWindow(_settings);
        var result = await dialog.ShowDialog<bool?>(this);
        if (result == true && dialog.ResultSettings != null)
        {
            _settings = dialog.ResultSettings;
            UpdateConnectionStatus();
            RefreshPendingBar();
            _ = LoadCloudIndexAsync();
            ShowToast("设置已保存，下次上传立即使用新配置");
        }
    }

    private void UpdateConnectionStatus()
    {
        SidebarStatus.Text = _settings.IsCloudConfigured ? "服务器连接就绪" : "请先完成服务器设置";
        SidebarOperator.Text = $"操作者：{_settings.OwnerUsername}（{AppSettings.PcOperator}）";
    }

    private static IBrush Brush(string color) => new SolidColorBrush(Color.Parse(color));
}

public sealed class MediaItemVm : INotifyPropertyChanged, IDisposable
{
    private Bitmap? _thumbnail;

    public string SourcePath { get; init; } = "";
    public string FileName { get; init; } = "";
    public MediaKind Kind { get; init; }
    public long Size { get; init; }

    public Bitmap? Thumbnail
    {
        get => _thumbnail;
        set
        {
            if (ReferenceEquals(_thumbnail, value)) return;
            _thumbnail = value;
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(Thumbnail)));
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(HasThumbnail)));
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(NoThumbnail)));
        }
    }

    public event PropertyChangedEventHandler? PropertyChanged;

    public bool HasThumbnail => Thumbnail != null;
    public bool NoThumbnail => Thumbnail == null;
    public string KindText => Kind == MediaKind.Video ? "视频" : "图片";
    public string MetaText => $"{KindText} · {FormatSize(Size)}";

    private static string FormatSize(long bytes)
    {
        if (bytes < 1024) return bytes + " B";
        if (bytes < 1024 * 1024) return (bytes / 1024.0).ToString("0.#") + " KB";
        return (bytes / 1024.0 / 1024.0).ToString("0.#") + " MB";
    }

    public void Dispose() => Thumbnail?.Dispose();
}

public sealed class LogItemVm
{
    public string Time { get; init; } = "";
    public string Room { get; init; } = "";
    public string User { get; init; } = "";
    public string Detail { get; init; } = "";
    public string Category { get; init; } = "";
    public string Title { get; init; } = "";
    public string Result { get; init; } = "";
    public bool HasDetail => Detail.Length > 0;
    public string SearchText { get; init; } = "";
    public IBrush BarColor { get; init; } = Brushes.Gray;
    public IBrush BadgeBackground { get; init; } = Brushes.LightGray;
    public IBrush BadgeForeground { get; init; } = Brushes.DimGray;

    public static LogItemVm From(CloudOpsRecord record)
    {
        var parts = record.Op.Split('·');
        var category = parts.Length > 0 ? parts[0] : "";
        var title = parts.Length > 1 ? parts[1] : record.Op;
        var result = parts.Length > 2 ? parts[2] : "";

        IBrush bar;
        IBrush badgeBg;
        IBrush badgeFg;
        if (result.Contains("失败", StringComparison.Ordinal))
        {
            bar = new SolidColorBrush(Color.Parse("#C9685A"));
            badgeBg = new SolidColorBrush(Color.Parse("#FBEAE7"));
            badgeFg = new SolidColorBrush(Color.Parse("#A64236"));
        }
        else if (result.Contains("成功", StringComparison.Ordinal))
        {
            bar = new SolidColorBrush(Color.Parse("#1F8A70"));
            badgeBg = new SolidColorBrush(Color.Parse("#E8F5EF"));
            badgeFg = new SolidColorBrush(Color.Parse("#176B56"));
        }
        else
        {
            bar = new SolidColorBrush(Color.Parse("#B9A16A"));
            badgeBg = new SolidColorBrush(Color.Parse("#F8F1DF"));
            badgeFg = new SolidColorBrush(Color.Parse("#8B6B24"));
        }

        return new LogItemVm
        {
            Time = record.Time,
            Room = record.Room.Length == 0 ? "—" : record.Room,
            User = record.User.Length == 0 ? "—" : record.User,
            Detail = record.Detail,
            Category = category,
            Title = title,
            Result = result.Length == 0 ? "记录" : result,
            SearchText = $"{record.Time} {record.Room} {record.Op} {record.User} {record.Detail}",
            BarColor = bar,
            BadgeBackground = badgeBg,
            BadgeForeground = badgeFg
        };
    }
}
