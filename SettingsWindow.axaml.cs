using Avalonia.Controls;
using Avalonia.Interactivity;
using GongyuPcUploader.Services;

namespace GongyuPcUploader;

public partial class SettingsWindow : Window
{
    private readonly AppSettings _original;

    public AppSettings? ResultSettings { get; private set; }

    public SettingsWindow() : this(SettingsService.Load()) { }

    public SettingsWindow(AppSettings settings)
    {
        InitializeComponent();
        _original = settings.Copy();
        ServerBox.Text = _original.ServerUrl;
        OwnerBox.Text = _original.OwnerUsername;
        CompressBox.IsChecked = _original.CompressMedia;
        AuthCodeBox.Text = "";
        TokenStatus.Text = string.IsNullOrWhiteSpace(_original.ServerToken)
            ? "尚未连接：请填写服务器授权码后点「连接并保存」。"
            : "已保存服务器令牌（不显示明文）。需要换账号时重新填授权码。";
    }

    private void Cancel_Click(object? sender, RoutedEventArgs e) => Close(false);

    private async void Save_Click(object? sender, RoutedEventArgs e)
    {
        var draft = BuildDraft();
        if (draft == null) return;
        var code = (AuthCodeBox.Text ?? "").Trim();
        if (code.Length == 0 && string.IsNullOrWhiteSpace(draft.ServerToken))
        {
            SetStatus("保存失败：首次连接必须填写服务器授权码。", true);
            return;
        }
        if (code.Length == 0 && !string.Equals(draft.ServerUrl, _original.ServerUrl, StringComparison.OrdinalIgnoreCase))
        {
            SetStatus("保存失败：更换服务器地址时必须重新填写授权码。", true);
            return;
        }

        SetBusy(true);
        try
        {
            using var client = new ServerHouseClient(draft);
            if (code.Length > 0)
            {
                SetStatus("正在用授权码连接服务器…", false);
                draft.ServerToken = await client.EnrollAsync(code, draft.OwnerUsername);
            }
            var stats = await client.GetStatsAsync();
            SettingsService.Save(draft);
            ResultSettings = draft;
            SetStatus($"连接成功：服务器共 {stats.Total} 套房源（1座 {stats.Tower1} / 2座 {stats.Tower2}）。", false);
            Close(true);
        }
        catch (Exception ex)
        {
            SetStatus("保存失败：" + ex.Message, true);
        }
        finally
        {
            SetBusy(false);
        }
    }

    private async void Test_Click(object? sender, RoutedEventArgs e)
    {
        var draft = BuildDraft();
        if (draft == null) return;
        var code = (AuthCodeBox.Text ?? "").Trim();
        if (code.Length == 0 && string.IsNullOrWhiteSpace(draft.ServerToken))
        {
            SetStatus("测试失败：请填写服务器授权码，或先保存过令牌。", true);
            return;
        }
        if (code.Length == 0 && !string.Equals(draft.ServerUrl, _original.ServerUrl, StringComparison.OrdinalIgnoreCase))
        {
            SetStatus("测试失败：更换服务器地址时必须重新填写授权码。", true);
            return;
        }

        SetBusy(true);
        try
        {
            using var client = new ServerHouseClient(draft);
            if (code.Length > 0)
            {
                SetStatus("正在验证授权码…", false);
                draft.ServerToken = await client.EnrollAsync(code, draft.OwnerUsername);
            }
            var stats = await client.GetStatsAsync();
            SetStatus($"连接正常：服务器共 {stats.Total} 套房源（1座 {stats.Tower1} / 2座 {stats.Tower2}）。", false);
        }
        catch (Exception ex)
        {
            SetStatus("测试失败：" + ex.Message, true);
        }
        finally
        {
            SetBusy(false);
        }
    }

    private AppSettings? BuildDraft()
    {
        var draft = new AppSettings
        {
            OwnerUsername = (OwnerBox.Text ?? "").Trim(),
            ServerUrl = (ServerBox.Text ?? "").Trim().TrimEnd('/'),
            ServerToken = _original.ServerToken,
            CompressMedia = CompressBox.IsChecked == true
        };
        draft.Normalize();
        if (!Uri.TryCreate(draft.ServerUrl, UriKind.Absolute, out var uri)
            || (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps))
        {
            SetStatus("服务器地址格式不正确：请填写 http:// 或 https:// 开头的完整地址。", true);
            return null;
        }
        return draft;
    }

    private void SetBusy(bool busy)
    {
        IsEnabled = !busy;
    }

    private void SetStatus(string message, bool error)
    {
        TestStatus.Text = message;
        TestStatus.Foreground = Avalonia.Media.Brush.Parse(error ? "#A64236" : "#176B56");
    }
}
