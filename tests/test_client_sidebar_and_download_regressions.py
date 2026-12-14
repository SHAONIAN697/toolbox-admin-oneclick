import unittest
from pathlib import Path


CLIENT_SOURCE = (
    Path(__file__).parents[1]
    / "src"
    / "ToolboxAdminApi-oneclick"
    / "client-template"
    / "ToolboxClient.cs"
)


class ClientSidebarAndDownloadRegressionTests(unittest.TestCase):
    def test_status_clock_uses_legacy_runtime_compatible_trim_end(self):
        source = CLIENT_SOURCE.read_text(encoding="utf-8")
        self.assertIn("status.Text.TrimEnd(new char[0])", source)
        self.assertNotIn("status.Text.TrimEnd()", source)

    def test_direct_file_urls_bypass_cloud_parser_and_require_segmented_download(self):
        self.assertIn("string directFileName = DirectDownloadFileNameFromText(url);", self.source)
        self.assertIn("if (IsHttpUrl(url) && !String.IsNullOrWhiteSpace(directFileName))", self.source)
        self.assertIn("result.Download == null && IsHttpUrl(originalUrl)", self.source)
        self.assertIn("服务器不支持 Range 分片下载，无法使用32线程下载。", self.source)
        attempt = self.method("private void DownloadFileAttempt(", "private bool TryCreateSegmentedDownloadPlan(")
        self.assertNotIn("DownloadFileSingleConnection(task, attempt);", attempt)

    def test_drive_path_trimming_uses_legacy_runtime_compatible_overload(self):
        self.assertNotIn("TrimEnd('\\\\')", self.source)
        self.assertIn("drive.Name ?? \"\").TrimEnd(new char[] { '\\\\' })", self.source)

    def test_direct_downloads_skip_visible_prepare_delay_and_use_short_probe_timeout(self):
        self.assertIn("LooksLikeDirectDownloadFile(originalUrl)", self.source)
        self.assertIn("int timeout = 12000;", self.source)

    def test_cloud_resolver_button_forwards_provider_headers_through_redirect_downloads(self):
        start = self.method("private void StartCloudResolverButtonDownload", "private string CloudResolverErrorMessage")
        self.assertIn('AsStringDictionary(Get(file, "headers"))', start)
        self.assertIn('AsStringDictionary(Get(file, "headers")), true, buttonId, GetText(file, "id", ""))', start)
        self.assertIn('GetText(file, "id", GetText(file, "name", ""))', start)
        self.assertIn("PrepareDownloadRequestWorker(originalUrl, displayName, customDirectory, deleteOnExit, backupUrl, backupPageUrl, downloadKey, packageGroupId, packagePrimary, downloadHeaders, skipUrlResolution, cloudButtonId, cloudFileId)", self.source)
        self.assertIn("bool skipUrlResolution = false", self.source)
        self.assertIn("skipUrlResolution\n                    ? CreateRawDownloadRequest(originalUrl, result.DisplayName, true)", self.source)
        raw_request = self.method("private DownloadRequest CreateRawDownloadRequest(", "private void DownloadFileSingleConnection(")
        self.assertIn("skipUrlResolution ? SafeDownloadFileName(displayName) : FileNameFromUrl(value)", raw_request)
        self.assertIn("result.DownloadHeaders = downloadHeaders == null", self.source)
        self.assertIn("task.DownloadHeaders[header.Key] = header.Value", self.source)
        refresh = self.method("private static bool CanRefreshCloudDownload", "private bool TrySwitchToBackupDownload")
        self.assertIn("task.CloudRefreshCount >= 1", refresh)
        self.assertIn("HttpStatusCode.Unauthorized", refresh)
        self.assertIn("HttpStatusCode.Forbidden", refresh)
        self.assertIn("HttpStatusCode.NotFound", refresh)
        self.assertIn('json.Serialize(new Dictionary<string, object> { { "buttonId", task.CloudButtonId }, { "fileId", task.CloudFileId } })', refresh)
        self.assertIn('if (GetText(file, "id", "") == task.CloudFileId)', refresh)
        self.assertIn("task.CloudRefreshCount++", refresh)
        self.assertIn("task.Url = GetText(match, \"url\", \"\")", refresh)
        worker = self.method("private void DownloadFileWorker", "private static bool CanRefreshCloudDownload")
        self.assertIn("if (CanRefreshCloudDownload(task, ex))", worker)
        self.assertIn("RefreshCloudDownload(task);", worker)
        request = self.method("private static HttpWebRequest CreateDownloadHttpRequest(DownloadTask task", "private static void TrySetReferer")
        self.assertIn("foreach (KeyValuePair<string, string> header in task.DownloadHeaders)", request)
        self.assertIn("TrySetReferer(request, header.Value)", request)
        self.assertIn('request.Headers[header.Key] = header.Value', request)

    @classmethod
    def setUpClass(cls):
        cls.source = CLIENT_SOURCE.read_text(encoding="utf-8")

    def method(self, start, end):
        begin = self.source.index(start)
        finish = self.source.index(end, begin)
        return self.source[begin:finish]

    def test_audio_sidebar_does_not_inject_unconfigured_pages(self):
        build_nav = self.method("private void BuildNav()", "private void QueueShowPage(")
        audio_branch = build_nav[build_nav.index("if (audioVariant)"):build_nav.index("if (tunerVariant || vst76Variant)")]
        self.assertIn('foreach (object item in AsList(Get(config, "sidebar")))', audio_branch)
        self.assertNotIn('AddAudioNavButton("toolbox"', audio_branch)
        self.assertIn("IsStudioOverviewPage(id, AsDict(Get(audioPages, id)))", audio_branch)
        self.assertIn('AddAudioNavButton(SoftwareCatalogPageId, "软件大全", "")', audio_branch)

    def test_vst76_sidebar_uses_backend_order_without_legacy_fixed_menu(self):
        build_nav = self.method("private void BuildNav()", "private void QueueShowPage(")
        vst_start = build_nav.index("if (vst76Variant)")
        vst_end = build_nav.index("if (!String.IsNullOrWhiteSpace(currentPage)", vst_start)
        vst_branch = build_nav[vst_start:vst_end]
        self.assertIn("foreach (object item in tunerSidebar)", vst_branch)
        self.assertIn("NavLabel(row, id, tunerPages)", vst_branch)
        for legacy_call in (
            'AddTunerNavButton("toolbox"',
            'AddTunerNavButton("driver"',
            'AddTunerNavButton("plugins"',
            'AddTunerNavButton("websites"',
        ):
            self.assertNotIn(legacy_call, vst_branch)
        self.assertIn('AddTunerNavButton(SoftwareCatalogPageId, "软件大全"', vst_branch)

    def test_vst76_overview_is_prioritized_when_configured(self):
        build_nav = self.method("private void BuildNav()", "private void QueueShowPage(")
        vst_branch = build_nav[build_nav.index("if (vst76Variant)"):]
        overview_add = vst_branch.index("if (tunerPages.ContainsKey(StudioOverviewPageId))")
        regular_loop = vst_branch.index("foreach (object item in tunerSidebar)", overview_add + 1)
        self.assertLess(overview_add, regular_loop)
        self.assertIn("PageLabel(AsDict(Get(tunerPages, StudioOverviewPageId)), StudioOverviewPageId)", vst_branch)
        self.assertIn("overviewLabel = NavLabel(row, StudioOverviewPageId, tunerPages)", vst_branch)
        self.assertIn("tunerAdded.Add(StudioOverviewPageId)", vst_branch)
        configured_home = self.method("private string ConfiguredVst76HomePageId", "private void BuildNav")
        self.assertLess(configured_home.index("StudioOverviewPageId"), configured_home.index("IsConfiguredVst76HomeLabel"))
        self.assertIn("Text = label", self.source)
        self.assertIn("AccessibleName = label", self.source)

    def test_flagship_overview_is_injected_when_sidebar_omits_it(self):
        build_nav = self.method("private void BuildNav()", "private void QueueShowPage(")
        vst_branch = build_nav[build_nav.index("if (vst76Variant)"):]
        self.assertIn("if (tunerPages.ContainsKey(StudioOverviewPageId))", vst_branch)
        self.assertIn('AddTunerNavButton(StudioOverviewPageId, overviewLabel', vst_branch)
        self.assertIn("if (tunerAdded.Contains(id)) continue;", vst_branch)
        self.assertIn("else if (navButtons.ContainsKey(StudioOverviewPageId)) ShowPage(StudioOverviewPageId);", vst_branch)

    def test_first_config_queues_post_layout_page_render(self):
        apply_config = self.method("private void ApplyConfig()", "private void ApplyTheme(")
        self.assertIn("configApplied = true;", apply_config)
        self.assertIn("BuildNav();", apply_config)
        self.assertNotIn("QueueInitialPageRender", self.source)

    def test_flagship_configured_buttons_use_catalog_style_icon_cards(self):
        self.assertIn("CreateVst76ConfiguredActionCard", self.source)
        group = self.method("private Panel CreateTunerGroup", "private Control CreateVst76ConfiguredActionCard")
        self.assertIn("bool useCards = vst76Variant && Vst76ConfiguredPageUsesCards();", group)
        self.assertIn("Control button = useCards", group)
        self.assertIn('vst76Variant && !useCards && action == "download"', group)
        card_rule = self.method("private bool Vst76ConfiguredPageUsesCards", "private Control CreateVst76ConfiguredActionCard")
        self.assertIn('buttonContentLayout == "icon_top"', card_rule)
        self.assertIn("ButtonContentLayoutAppliesToCurrentPage()", card_rule)
        self.assertNotIn('GetText(item, "icon", "")', card_rule)
        card = self.method("private Control CreateVst76ConfiguredActionCard", "private Control CreateTunerActionButton")
        self.assertIn("CreateSoftwareCatalogIconImage(iconEntry, accent, 44)", card)
        self.assertIn("QueueSoftwareCatalogIconLoad(iconUrl, icon)", card)
        self.assertIn("RunResourceItemAction(item, info)", card)
        self.assertIn("CreateVst76InlineProgress(nameText, true)", card)

    def test_configured_home_label_is_not_replaced_by_flagship_overview(self):
        home_match = self.method("private bool IsVst76HomePage", "private bool IsConfiguredVst76HomeLabel")
        self.assertIn("Vst76HomePageId", home_match)
        self.assertIn("StudioOverviewPageId", home_match)
        self.assertNotIn('String.Equals(label, "首页"', home_match)
        show_page = self.method("private void ShowPage(string id)", "private void ShowTemplateUtilityPage(")
        self.assertIn("IsVst76HomePage(id, AsDict(Get(pages, id)))", show_page)
        self.assertIn("RenderVst76HomePage();", show_page)
        self.assertIn('title.Text = "系统概览";', show_page)
        self.assertIn('RenderSections(AsList(Get(page, "sections")));', show_page)

    def test_brand_avatar_keeps_remote_loader_and_can_retry(self):
        loader = self.method("private void ApplyAppIcon", "private void SetAppIconImage")
        self.assertIn("LoadRemoteImage(resolved, 34, 34)", loader)
        self.assertIn('failedIcons.Remove("app|" + cacheKey)', loader)
        self.assertNotIn("LoadEmbeddedBrandIcon", loader)

    def test_flagship_overview_is_responsive_and_has_no_vertical_scrollbar(self):
        overview = self.method("private void RenderVst76HomePage", "private void ResetVst76HomeControls")
        self.assertIn("ResetContentScrollState();", overview)
        self.assertIn("content.AutoScroll = false;", overview)
        self.assertIn("content.VerticalScroll.Visible = false;", overview)
        self.assertIn("Vst76OverviewUsesCompactLayout()", self.source)
        self.assertIn("int maxColumns = Math.Max(3", self.source)
        scrolling = self.method("private void UpdateContentScrolling", "private void BuildResourceSearchChrome")
        self.assertIn("vst76Variant && IsVst76HomePage", scrolling)
        self.assertIn("content.AutoScroll = false;", scrolling)

    def test_configured_button_icons_are_broadcast_and_retry_after_transient_failure(self):
        icon_loader = self.method("private void QueueSoftwareCatalogIconLoad", "private static byte[] DownloadSoftwareCatalogIconBytes")
        self.assertIn("softwareCatalogIconTargets", self.source)
        self.assertIn("if (!targets.Contains(target)) targets.Add(target);", icon_loader)
        self.assertIn("foreach (PictureBox pending in targets)", icon_loader)
        self.assertNotIn("ScheduleSoftwareIconRefresh", icon_loader)
        self.assertIn("ApplySoftwareCatalogIcon(pending, data)", icon_loader)
        button_loader = self.method("private void QueueButtonIconLoad(string url, Control target, int size)", "private void ApplyButtonIconImage")
        self.assertIn("for (int attempt = 0; attempt < 3 && image == null; attempt++)", button_loader)
        self.assertIn("buttonIconTargets", self.source)
        self.assertIn("if (!targets.Contains(target)) targets.Add(target);", button_loader)
        self.assertIn("foreach (Control pending in targets)", button_loader)
        self.assertIn("buttonIconTargets.Remove(cacheKey)", button_loader)
        self.assertNotIn("RenderCurrentVisiblePage", button_loader)
        self.assertNotIn("ScheduleBusinessIconRefresh", self.source)

    def test_async_icon_updates_only_live_controls_and_keeps_the_current_flagship_page_route(self):
        apply_icon = self.method("private void ApplyButtonIconImage", "private Image LoadRemoteImage")
        self.assertIn("target.IsDisposed || target.Disposing", apply_icon)
        self.assertIn("target.Invalidate();", apply_icon)
        self.assertNotIn("RenderCurrentVisiblePage", apply_icon)
        self.assertNotIn("ClearChildControls", apply_icon)
        self.assertIn("picture.Image = new Bitmap(image);", apply_icon)
        self.assertNotIn("businessIconRefreshTimer", self.source)

        home = self.method("private bool IsVst76HomePage", "private bool IsConfiguredVst76HomeLabel")
        self.assertIn('String.Equals((label ?? "").Trim(), "系统概览"', home)
        self.assertIn("NavLabel(row, id, pages)", home)

        queue = self.method("private void QueueShowPage", "private void QueueContentResizeRender")
        self.assertIn("ShowPage(id);", queue)
        self.assertNotIn("RenderCurrentVisiblePage();", queue)

    def test_button_count_does_not_create_a_resize_render_loop_without_icons(self):
        shell = self.method("private void BuildShell()", "private void BuildAudioShell()")
        self.assertIn("Avoid recursive FlowLayoutPanel resize/render loops", shell)
        self.assertIn("content.Resize += delegate", shell)
        resize = self.method("private void QueueContentResizeRender()", "private void EnsureContentResizeTimer()")
        self.assertIn("Math.Abs(width - lastResizeRenderWidth) < 8", resize)
        self.assertIn("Math.Abs(height - lastResizeRenderHeight) < 8", resize)
        self.assertIn("softwareCatalogLayoutUpdating || contentRendering", resize)
        timer = self.method("private void EnsureContentResizeTimer()", "private void RenderCurrentVisiblePage()")
        self.assertIn("contentResizeTimer.Interval = 120;", timer)
        self.assertIn("RenderCurrentVisiblePage();", timer)
        self.assertNotIn("QueueContentResizeRender();", timer)

    def test_non_studio_variants_hide_overview_by_id_or_label(self):
        self.assertIn("private bool IsStudioOverviewPage", self.source)
        self.assertIn('String.Equals(label.Trim(), "系统概览", StringComparison.OrdinalIgnoreCase)', self.source)
        self.assertIn("if (!studioVariant && IsStudioOverviewPage", self.source)

    def test_button_download_policy_reaches_tasks_records_and_paused_state(self):
        required = (
            'GetText(item, "download_directory", GetText(item, "download_path", ""))',
            'BoolValue(item, "download_delete_on_exit", false)',
            "EnsureWritableDownloadDirectory(customDirectory)",
            "task.CustomDownloadDirectory = result.CustomDirectory;",
            "task.DeleteOnExit = result.DeleteOnExit;",
            "state.CustomDownloadDirectory = task.CustomDownloadDirectory;",
            "task.CustomDownloadDirectory = state.CustomDownloadDirectory ?? \"\";",
            "DeleteOnExit = deleteOnExit",
            "record != null && record.DeleteOnExit",
        )
        for value in required:
            self.assertIn(value, self.source)

    def test_download_cleanup_is_not_blocking_form_close(self):
        closing = self.method("protected override void OnFormClosing", "private void PositionSettingsPanel")
        self.assertIn("ThreadPool.QueueUserWorkItem", closing)
        self.assertIn("CleanupDownloadedFilesOnExit", closing)

    def test_legacy_hta_backup_url_retries_before_backup_page(self):
        hta = (
            CLIENT_SOURCE.parent / "toolbox.hta"
        ).read_text(encoding="utf-8")
        self.assertIn("function downloadUrl(url, backupUrl, backupPageUrl, isBackup, backupAttempt)", hta)
        self.assertIn("if (isBackup && backupAttempt < 5)", hta)
        self.assertIn('downloadUrlInternal(url, \"\", backupPageUrl, true, nextAttempt, onComplete, displayName, downloadHeaders);', hta)
        self.assertIn("if (backupPageUrl)", hta)

    def test_legacy_hta_resolver_action_uses_server_queue_endpoint(self):
        hta = (CLIENT_SOURCE.parent / "toolbox.hta").read_text(encoding="utf-8")
        self.assertIn('else if (action === "cloud_resolve_download") resolveAndDownload(buttonId);', hta)
        self.assertIn('"/api/cloud-resolver/button-download"', hta)
        self.assertIn('xhr.setRequestHeader("X-Client-Api-Key"', hta)
        self.assertIn('JSON.stringify({ buttonId: buttonId })', hta)
        self.assertIn('contentType.indexOf("text/html")', hta)
        self.assertIn('if (action === "link") openUrl(target);', hta)
        self.assertIn("resolvedDownloadQueue.push(files[i]);", hta)
        self.assertIn("startResolvedDownloadQueue();", hta)
        self.assertIn('file.headers || {}', hta)


if __name__ == "__main__":
    unittest.main()
