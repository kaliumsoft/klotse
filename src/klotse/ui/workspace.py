import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from time import monotonic, perf_counter

from kubernetes.client.exceptions import ApiException
from PySide6.QtCore import QEvent, QObject, QSignalBlocker, QSize, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QFont, QKeySequence
from PySide6.QtWidgets import (QComboBox, QCompleter, QLineEdit, QToolButton, QDialog, QDockWidget, QHBoxLayout, QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox,
                               QStyle, QTabWidget, QToolBar, QSizePolicy, QWidget,
                               QDialogButtonBox, QFormLayout, QListWidget, QListWidgetItem, QPushButton, QSpinBox, QVBoxLayout)
from shiboken6 import isValid

from ..k8s.api_index import ApiIndex
from ..k8s.process_env import environment
from ..k8s.permissions import Permissions
from ..k8s.helm import HelmError, helm_uninstall_args
from ..k8s.resources import (CRD_GROUP_COLUMNS, DELETABLE_KINDS, HELM_COLUMNS, SPEC_BY_KEY, SPEC_BY_KIND, SPECS, crd_groups,
                             custom_columns)
from ..plugins.host import PluginHost, read_metrics, resource_info
from ..workers import Worker
from .account_directory import AccountDirectory, ConfigMapDirectory, IngressClassDirectory, LabelDirectory, SecretDirectory, ServiceDirectory
from .api_index_loader import ApiIndexLoader
from .apply_dialog import ApplyDialog
from .binding_editor import BINDING_KINDS, BindingEditDialog, care_warnings
from .command_view import CommandView
from ..k8s.clone import clone_manifest
from ..k8s.disable import DISABLED_ANNOTATION, previous_bounds
from .disable_settings import DisableSelector
from ..k8s import gateway as gateway_api
from ..k8s.timing import name_of, timings
from . import big_clusters
from . import confirm
from .action_icons import action_icon
from .tab_scroll import ScrollableTabBar
from ..k8s.client import HUGE_PODS
from .activity_log import Activity, ActivityPanel
from .compare_dialog import CompareDialog
from .crd_delete_dialog import CrdDeleteDialog
from .wording import counted, plural_label
from .diagnostics_dialog import DiagnosticsDialog
from . import analysis_window as aw
from .health_dialog import HealthDialog
from .unused_dialog import UnusedDialog
from .preflight_dialog import PreflightDialog
from .review_dialog import CANCEL, EDIT, SAVE, ReviewDialog, diff_text
from .metrics_dialog import MetricsDialog
from .metrics_sources import METRICS_SERVER, ForwardDefaults, MetricsSources
from .metric_query_settings import QueryDefaults
from .metrics_query_dialog import MetricsQueryDialog
from .prometheus_source_dialog import FORWARD, PrometheusSourceDialog
from .security_dialog import SecurityDialog
from .trivy_dialog import ReportDialog, TrivyDialog
from .rbac_dialog import RbacDialog
from .rightsizing_dialog import RightSizingDialog
from ..k8s import health, metrics_history, pod_security, prometheus, schema as schema_help, trivy, unused, workload_navigation
from .customizations import LabelSettings
from .helm_dialog import HelmReleaseDialog
from .detail_panel import DetailPanel
from .edit_dialog import EditDialog
from .load_errors import brief, describe, explain
from .log_view import LogView
from .multi_log import MultiLogView
from ..k8s.selectors import selector_text, valid_selector
from .namespace_dialog import NamespaceDialog
from .namespace_pins import NamespacePins
from .node_bar import NodeActionBar
from .node_dialogs import DebugDialog, DrainDialog, NodeShellDialog
from .capacity_dialog import CapacityDialog
from .permissions_dialog import PermissionsDialog
from .search_dialog import SearchDialog
from .file_browser import FileBrowserDialog
from .file_copy import UPLOAD, FileCopies, FileCopyDialog, FileCopyPanel
from ..k8s import remote_files
from . import embedded_terminal
from .port_forward import explain_failure, PortForwardDialog, PortForwardPanel, PortForwards, forward_ports
from .saved_filters import SavedFilters
from .saved_forwards import SavedForwards
from .pod_view import CONTAINER_COLUMNS, PodActionBar, container_rows, pod_containers
from .plugin_actions import PluginActionRunner
from .overview import CLUSTER_CARDS, POD_COLUMNS, WORKLOAD_CARDS, OverviewView, metric_format
from .refresh_policy import RefreshSettings, is_manual
from .resource_table import ResourceTable
from .rollout_dialog import RolloutDialog
from .role_editor import RULE_KINDS, RoleEditDialog, aggregated_note, confirm_risky
from .service_account_editor import ServiceAccountEditDialog
from .data_editor import DATA_KINDS, DataEditDialog, new_manifest
from .network_editor import NetworkEditDialog, new_manifest as network_manifest
from .network_model import NETWORK_KINDS
from .workload_editor import WorkloadEditDialog
from .workload_model import CREATABLE_KINDS, EDIT_KINDS, skeleton
from .scale_monitor import ScaleMonitor
from .terminal import debug_args, kubectl_args, kubectl_base, node_shell_args, open_terminal
from . import theme
from .terminal_settings import TerminalSettings
from .watcher import ChangeWatcher

ALL_NS = "All namespaces"
DEFAULT_NS = "default"  # what a newly opened cluster is scoped to
MAX_REPLICAS = 10000
NODE_PODS_TTL_S = 20  # a node on screen is not recounted more often than this
NODE_PODS_REFRESH_MS = 60_000  # background recount of every node
POD_IDLE_S = 1.5  # the paged Pods list keeps loading the next page after this much quiet
NODE_PODS_BIG_REFRESH_MS = 300_000  # the same in big-cluster mode: the count reads every pod
CLUSTER_WORKER_THREADS = 2  # isolate a slow cluster without creating one thread per refresh
CLUSTER_WORKER_MAX_THREADS = 4
CLUSTER_WORKER_QUEUE_HIGH = 2  # queued jobs before a busy pool is considered under pressure
CLUSTER_WORKER_SCALE_UP_TICKS = 3  # seconds of sustained pressure before adding one worker
CLUSTER_WORKER_SCALE_DOWN_TICKS = 10  # seconds idle before removing one worker


def parse_scale(text, current):
    """New replica count from "5" (absolute) or an operation on the current count: *2 /2 +1 -1 (/ rounds up)."""
    match = re.fullmatch(r"\s*([*x×/+-]?)\s*(\d+)\s*", text or "")
    if not match:
        raise ValueError(f"Cannot read “{(text or '').strip()}”. Use a number, or *2, /2, +1, -1.")
    op, value = match[1], int(match[2])
    if op in ("*", "x", "×"):
        new = current * value
    elif op == "/":
        if value == 0:
            raise ValueError("Cannot divide by zero.")
        new = -(-current // value)
    elif op == "+":
        new = current + value
    elif op == "-":
        new = current - value
    else:
        new = value
    return max(0, min(MAX_REPLICAS, new))
AUTO_REFRESH_MS = 10_000  # the foreground list reloads this often (default)
WATCH_DEBOUNCE_MS = 800  # a burst of change events becomes one reload
AUTO_REFRESH_CHOICES = [("5s", 5_000), ("10s", 10_000), ("30s", 30_000), ("60s", 60_000)]
KIND_VIEW = {"Deployment": "deployments", "ReplicaSet": "replicasets", "StatefulSet": "statefulsets"}


class _CheckZone(QObject):
    """A release in the first few pixels of a namespace row toggles its box (#525): the list stays open. Anywhere else the
    row is chosen on its own, as before."""
    ZONE = 28  # pixels from the row's left edge that count as the box

    def __init__(self, workspace):
        super().__init__(workspace)
        self.workspace = workspace

    def eventFilter(self, watched, event):
        if event.type() != QEvent.MouseButtonRelease:
            return False
        view = self.workspace.ns_combo.view()
        point = event.position().toPoint()
        index = view.indexAt(point)
        if not index.isValid() or index.row() == 0:  # All namespaces has no box
            return False
        if point.x() - view.visualRect(index).left() > self.ZONE:
            return False
        self.workspace._tick_namespace(index.data())
        return True


@dataclass(frozen=True)
class _PodLoad:
    rows: list
    pager: object = None
    refused: tuple = ()  # (namespace, explanation) for each chosen namespace that could not be read (#525)


class _PagerSet:
    """Several PodPagers read as one (#525, huge clusters): `next()` takes the next page of the namespaces in turn, skipping
    the ones that are finished. It has the same fields the list's Load more and paging text use."""

    def __init__(self, pagers):
        self.pagers, self.busy, self._turn = list(pagers), False, 0

    @property
    def done(self):
        return all(pager.done for pager in self.pagers)

    @property
    def loaded(self):
        return sum(pager.loaded for pager in self.pagers)

    @property
    def total(self):
        totals = [pager.total for pager in self.pagers]
        return sum(totals) if totals and all(total is not None for total in totals) else None

    def next(self):
        for offset in range(len(self.pagers)):
            index = (self._turn + offset) % len(self.pagers)
            if not self.pagers[index].done:
                self._turn = (index + 1) % len(self.pagers)
                return self.pagers[index].next()
        return []


class _InputFilter(QObject):
    """Calls `callback()` for every key press, mouse press or wheel event of the widgets it is installed on; never swallows one."""

    TYPES = (QEvent.KeyPress, QEvent.MouseButtonPress, QEvent.Wheel)

    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self.callback = callback

    def eventFilter(self, watched, event):
        if event.type() in self.TYPES:
            self.callback()
        return False


def _uid_of(row):
    """The UID of the object a row shows: the precondition that makes a delete refuse a replacement with the same name (#651)."""
    return str((((getattr(row, "raw", None) or {}).get("metadata")) or {}).get("uid") or "")


class ClusterWorkspace(QMainWindow):
    """Everything for one cluster: its own connection, view tabs, namespace filter, details and log docks.

    Embedded as a tab of the main window, so several clusters can be open side by side.
    """

    message = Signal(str)  # status-bar text for the shell (progress and load messages)
    result = Signal(str)  # an action's outcome: the shell keeps it on the status bar for a while (#497)
    state = Signal(str)  # connecting | connected | failed
    failed = Signal(str)  # connection error text; the shell closes this workspace
    overview_updated = Signal(object)  # the cluster overview data, for the optional all-clusters page
    view_opened = Signal(str)  # view key now showing, so the navigator can follow
    crd_groups_found = Signal(list)  # [(view key, label, tooltip)]: the navigator lists them under Custom Resources > Groups
    big_changed = Signal(bool)  # big-cluster mode switched on or off
    big_detected = Signal(int, int)  # (nodes, pods): the Overview shows this cluster is big and Klotse is not in big mode yet
    gateway_found = Signal(list)  # [(view key, label)] when the cluster serves the Gateway API; the navigator shows a group
    karpenter_found = Signal(list)  # [(view key, label)] when the cluster runs Karpenter; the navigator shows a group
    customize_requested = Signal(str)  # a table's Columns… button was clicked (kind: Node or Pod)
    read_only_changed = Signal(bool)

    def __init__(self, service, context, parent=None, label_settings=None, terminal_settings=None, plugins=None, audit_log=None):
        super().__init__(parent)
        self._helm_running, self._rolling_back = set(), set()  # (namespace, name) with an action in progress
        self.activity = Activity()  # results and errors of this session's actions (Logs & activity > Activity)
        self.result.connect(lambda text: self.activity.add(True, text))
        self.service = service
        self.audit_log = audit_log  # the local change log (ui/audit_log.AuditLog) or None
        self.context = context
        self.display_name = context  # the cluster's alias; MainWindow sets it (the analysis windows' titles use it, #499)
        if audit_log is not None:  # the service reports what its @mutating methods did
            service.audit = lambda action, target, result, detail='': audit_log.record(self.context, action, target, result, detail)
        self.label_settings = label_settings if label_settings is not None else LabelSettings(parent=self)
        self.terminal_settings = terminal_settings if terminal_settings is not None else TerminalSettings(parent=self)
        self.forward_defaults = ForwardDefaults(self.label_settings.store)  # Preferences: SSL and certificates for port-forwards
        self.metrics_sources = MetricsSources(self.label_settings.store)  # the Prometheus / VictoriaMetrics service chosen for this cluster
        self._schemas = {}  # OpenAPI document path -> the document, for the YAML editor's schema help
        self._prometheus = None  # None = not looked for yet, False = none found, else the ref that answered
        self.refresh_settings = RefreshSettings(self.label_settings.store)  # which lists reload only on request
        # Keep a slow or unreachable cluster from occupying the application's shared worker pool. Two workers
        # preserve enough concurrency for an overview's independent reads while keeping this experiment bounded.
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(CLUSTER_WORKER_THREADS)
        self._pool_scale_up_ticks = 0
        self._pool_idle_ticks = 0
        self._pool_tuner = QTimer(self, interval=1000)
        self._pool_tuner.timeout.connect(self._tune_pool)
        self._pool_tuner.start()
        self._workers = set()
        self._loads = {}  # view -> latest requested namespace
        self._load_serial = {}  # view -> number of the newest load; results of older (abandoned) loads are dropped
        self._loading = set()
        self._pending_loads = set()
        self._closed = False
        self.read_only = False  # read-only mode: every change is refused (see set_read_only)
        self.helm_runner = subprocess.run  # how `helm uninstall` is run (tests replace it)
        self.port_forwards = PortForwards(parent=self, variables=lambda _context: self.process_variables())  # the kubectl port-forward processes of this cluster
        self._source_forward = None  # the forward a usage history window reads Prometheus through, while it runs
        self._forward_users = set()  # the usage windows using it; the forward stops when the last one closes
        self._terminal_hosts = []  # embedded terminal sessions: each in its own window, or docked in this one
        self.file_copies = FileCopies(parent=self, variables=lambda _context: self.process_variables())  # the kubectl cp processes of this cluster
        self.permissions = None  # the user's rules in the namespace in front (k8s.permissions.Permissions), or None when unknown
        self._opened_default = False
        self.review_changes = True  # View > Review changes before saving: a server dry run and a diff before an edit is stored
        self.big = False
        self.huge = False  # a big cluster with at least HUGE_PODS pods (known after its Overview loaded): the Pods list is read in pages
        self._pod_pager = None
        self._pods_refused = ()  # _PodLoad.refused of the rows shown: non-empty while that list is partial
        self._pod_last_input = 0.0  # monotonic time of the last click, key or wheel in the Pods list (idle loading waits for quiet)
        self.pod_idle_s = POD_IDLE_S
        self._pod_idle_timer = QTimer(self, singleShot=True)
        self._pod_idle_timer.timeout.connect(self._load_more_when_idle)
        self._custom_kinds = {}  # kind -> (group, version, plural, namespaced) for the custom resources that can be edited (Gateway API)
        self.restore_namespace = None  # the namespace chosen when the session was saved; used once, when the list arrives
        self._ready = False  # set once connected
        self._opening = False
        self._deferred_views = set()
        self._auto_timer = QTimer(self, interval=AUTO_REFRESH_MS)
        self._auto_timer.timeout.connect(self._auto_refresh)
        self._node_pods = {}  # node -> last counted pods, kept so a reload does not blank the column
        self._pod_tabs = {}  # view key -> {"row": PodRow, "bar": PodActionBar, "table": ResourceTable}
        self._node_bars = {}  # node -> (action bar of its "pods on this node" tab, row it was opened from)
        self._node_pods_at = {}  # node -> when it was last counted (monotonic seconds)
        self._node_pods_busy = self._node_pods_all_again = False
        self._node_pods_timer = QTimer(self, interval=NODE_PODS_REFRESH_MS)
        self._node_pods_timer.timeout.connect(self._refresh_all_node_pods)
        self._watchers = []
        self._watched = None  # (view key, namespace) the running watches belong to
        self._watch_timer = QTimer(self, interval=WATCH_DEBOUNCE_MS, singleShot=True)
        self._watch_timer.timeout.connect(self._watch_reload)
        self._clock = perf_counter  # tests replace it
        self._last_done = {}  # view key -> when its last load finished (big-cluster mode counts the refresh interval from here)
        self._reload_timers = {}
        self._last_load = {}  # view key -> when its last load started; watch reloads wait for the refresh interval
        self._watch_late = QTimer(self, singleShot=True)
        self._watch_late.timeout.connect(self._watch_reload)
        self.setWindowFlags(Qt.Widget)
        # side docks span the full height; the log dock sits under the central tabs only
        self.setCorner(Qt.BottomLeftCorner, Qt.LeftDockWidgetArea)
        self.setCorner(Qt.BottomRightCorner, Qt.RightDockWidgetArea)

        # Plugins (see klotse.plugins): extra columns on the tables, filled in off the GUI thread. None = no plugins.
        self.plugins = plugins
        self.plugin_host = (
            PluginHost(plugins, context, self._run, parent=self,
                       api_client=lambda: self.service.api_client(),
                       read_persistent_volume=getattr(self.service, "read_persistent_volume", None))
            if plugins is not None else None
        )
        self.plugin_runner = PluginActionRunner(self) if plugins is not None else None
        self._build_views()
        self.apply_label_columns()
        for table in self.resource_tables():
            table.permission_check = self.permission_for
            self._wire_refresh(table)
            table.enable_saved_filters(SavedFilters(self.label_settings.store), self.context)
            if table is self.overview.events_table:
                table.saved_button.hide()  # the compact overview events panel has no filter controls
        self.label_settings.changed.connect(self.apply_label_columns)
        if self.plugin_host is not None:
            for table in self.resource_tables():
                self._hook_table(table)
            plugins.settings_changed.connect(self.plugin_host.forget)  # new settings: what was fetched may be wrong now
            self.plugin_host.overview_updated.connect(self._apply_plugin_overview)
            plugins.changed.connect(self._plugins_changed)
            plugins.retry_requested.connect(self._retry_plugin)
            self.plugin_host.updated.connect(self._plugins_updated)

        # central: closable tabs, one per opened view (the widgets persist when a tab is closed)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("workspaceTabs")
        self.tabs.setAccessibleName(f"Resource views for {context}")
        self.tabs.setTabBar(ScrollableTabBar())
        self.tabs.setTabsClosable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self._close_view)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tabs)

        # right: object details
        self.detail = DetailPanel()
        self.detail.events_requested.connect(self._load_events)
        self.detail.related_requested.connect(self._load_related)
        self.detail.goto_object.connect(self.go_to_object)
        self.detail_dock = QDockWidget("Details", self)
        self.detail_dock.setObjectName("detailsDock")
        # A compact title-bar control keeps Details easy to detach and gives the floating
        # window an explicit way to return to the workspace.
        detail_titlebar = QWidget(self.detail_dock)
        detail_title_layout = QHBoxLayout(detail_titlebar)
        detail_title_layout.setContentsMargins(8, 0, 4, 0)
        detail_title_layout.setSpacing(6)
        detail_title = QLabel("Details", detail_titlebar)
        detail_title.setStyleSheet("font-weight: 600;")
        detail_title_layout.addWidget(detail_title)
        detail_title_layout.addStretch(1)
        self.detail_dock_button = QToolButton(detail_titlebar)
        self.detail_dock_button.setAutoRaise(True)
        self.detail_dock_button.setIconSize(QSize(16, 16))
        self.detail_dock_button.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self.detail_dock_button.setIcon(action_icon("detach"))
        self.detail_dock_button.setToolTip("Detach Details panel")
        self.detail_dock_button.setAccessibleName("Detach Details panel")
        self.detail_dock_button.clicked.connect(
            lambda: self.detail_dock.setFloating(not self.detail_dock.isFloating()))
        detail_title_layout.addWidget(self.detail_dock_button)
        close_button = QToolButton(detail_titlebar)
        close_button.setAutoRaise(True)
        close_button.setIcon(self.style().standardIcon(QStyle.SP_TitleBarCloseButton))
        close_button.setToolTip("Close Details panel")
        close_button.setAccessibleName("Close Details panel")
        close_button.clicked.connect(self._close_details)
        self._details_auto_hidden = False  # Details hidden for the idle Overview, to come back on another tab (#822)
        self.detail_dock.toggleViewAction().triggered.connect(self._details_chosen)
        detail_title_layout.addWidget(close_button)
        self.detail_dock.setTitleBarWidget(detail_titlebar)
        self.detail_dock.topLevelChanged.connect(self._sync_detail_dock_button)
        self.detail_dock.setWidget(self.detail)
        self.addDockWidget(Qt.RightDockWidgetArea, self.detail_dock)
        self.detail_dock.dockLocationChanged.connect(self._limit_dock)
        self.detail_dock.topLevelChanged.connect(self._limit_dock)

        # bottom: log tabs, hidden until the first logs are opened
        self.log_tabs = QTabWidget()
        self.log_tabs.setAccessibleName(f"Logs and activity for {context}")
        self.log_tabs.setTabsClosable(True)
        self.log_tabs.setDocumentMode(True)
        self.log_tabs.tabCloseRequested.connect(self._close_log_tab)
        self.log_dock = QDockWidget("Logs && activity", self)
        self.log_dock.setWidget(self.log_tabs)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.log_dock)
        self.log_dock.hide()
        self._log_dock_sized = False

        for widget, _ in self.views.values():
            tables = widget.tables() if isinstance(widget, OverviewView) else [widget]
            for t in tables:
                self._wire_workload_navigation(t)
                t.selected.connect(lambda row, table=t: self._show_detail_row(table, row))
            if isinstance(widget, OverviewView):  # pending/failed pods listed on an overview behave like the Pods tab
                widget.pods_table.edit_requested.connect(self.edit_resource)
                widget.pods_table.action_requested.connect(self.pod_action)
                widget.pods_table.goto_requested.connect(self.go_to)
                widget.pods_table.bulk_requested.connect(self.bulk_action)
                widget.pods_table.port_forward_requested.connect(self.start_port_forward)
                widget.pods_table.duplicate_requested.connect(self.copy_resource)
                widget.pods_table.copy_files_requested.connect(self.copy_files)
                self._wire_pod_list_extras(widget.pods_table)
            if isinstance(widget, ResourceTable):
                if widget.kind in (*CREATABLE_KINDS, *DATA_KINDS, *NETWORK_KINDS):  # these kinds can be created from their list
                    widget.enable_new()
                    widget.new_requested.connect(lambda *_a, k=widget.kind: self.create_resource(k))
                widget.customize_requested.connect(self.customize_requested)
                if widget is self.pod_table:
                    widget.more_requested.connect(self.load_more_pods)
                    self._watch_pod_input(widget)
                self._wire_table_actions(widget)
        self.ns_table.new_requested.connect(self.new_namespace)
        self.node_table.visible_changed.connect(self._update_node_pods)

        bar = QToolBar()
        bar.setMovable(False)
        self.addToolBar(bar)
        self.scope_breadcrumb = QLabel(self.context)
        self.scope_breadcrumb.setObjectName("scopeBreadcrumb")
        bar.addWidget(self.scope_breadcrumb)
        scope_space = QWidget()
        scope_space.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(scope_space)
        self.ns_combo = QComboBox()
        self.ns_combo.setAccessibleName("Filter resource lists by namespace")
        self.ns_combo.addItems([ALL_NS, DEFAULT_NS])
        self.ns_combo.setCurrentIndex(1)  # start in the "default" namespace; _set_namespaces falls back if it does not exist
        self._chosen_namespaces, self._setting_chosen = (), False  # several namespaces (#525); () means the combo's one
        # Searchable like the label picker: type any part of a name to filter the list. Only the chosen item counts
        # (see namespace()), so a half-typed name never scopes a load.
        self.ns_combo.setEditable(True)
        # The themed native drop-down is not consistently visible on every platform;
        # use one explicit affordance instead of rendering two arrows.
        self.ns_combo.setStyleSheet("QComboBox::drop-down { width: 0px; border: 0; }")
        self.ns_dropdown_action = self.ns_combo.lineEdit().addAction(
            action_icon("dropdown"), QLineEdit.TrailingPosition
        )
        self.ns_dropdown_action.setObjectName("namespaceDropdownAction")
        self.ns_dropdown_action.setText("Show namespace choices")
        self.ns_dropdown_action.setToolTip("Show namespace choices")
        self.ns_dropdown_action.triggered.connect(self.ns_combo.showPopup)
        self.ns_combo.setInsertPolicy(QComboBox.NoInsert)
        self.ns_combo.setMinimumContentsLength(18)
        self.ns_combo.setToolTip("Type to search the namespaces")
        completer = QCompleter(self.ns_combo.model(), self.ns_combo)
        completer.setFilterMode(Qt.MatchContains)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.ns_combo.setCompleter(completer)
        self.ns_combo.lineEdit().editingFinished.connect(self._reset_ns_text)
        self.ns_combo.activated.connect(lambda _index: self._plain_namespace_chosen())
        self._check_zone = _CheckZone(self)
        self.ns_combo.view().viewport().installEventFilter(self._check_zone)
        # the selector only applies to namespaced lists, so it is hidden on cluster-wide views (see _sync_ns_selector)
        self.pins = NamespacePins(self.label_settings.store)
        self._ns_names = []
        self.pin_button = QToolButton()
        self.pin_button.setAutoRaise(True)
        self.pin_button.setAccessibleName("Pin current namespace")
        self.pin_button.clicked.connect(self.toggle_pin)
        self._ns_actions = [bar.addWidget(QLabel(" Namespace: ")), bar.addWidget(self.ns_combo), bar.addWidget(self.pin_button)]
        self.ns_combo.currentIndexChanged.connect(lambda _=None: self._sync_pin_button())
        self.ns_combo.currentIndexChanged.connect(lambda _=None: None if self._setting_chosen else self._forget_several())
        self._sync_pin_button()
        self.panes_button = QToolButton(text="Panels")
        self.panes_button.setAccessibleName("Show or hide workspace panels")
        self.panes_button.setToolTip("Show or hide Details and Logs & activity panels")
        self.panes_button.setPopupMode(QToolButton.InstantPopup)
        self.panes_menu = QMenu(self.panes_button)
        self.panes_menu.addAction(self.detail_dock.toggleViewAction())
        self.panes_menu.addAction(self.log_dock.toggleViewAction())
        self.panes_button.setMenu(self.panes_menu)
        bar.addWidget(self.panes_button)
        refresh = QAction("Refresh", self)
        refresh.setIcon(action_icon("refresh"))
        refresh.setShortcut(QKeySequence.Refresh)
        refresh.setToolTip(f"Reload the current lists ({refresh.shortcut().toString(QKeySequence.NativeText)})")
        refresh.triggered.connect(self.refresh)
        bar.addAction(refresh)
        bar.addSeparator()
        # One control, one place: "Auto-refresh: Off / 5 s / 10 s / 30 s / 60 s". `auto_action` is the on/off state behind it (not on the
        # toolbar), so the code that asks "is auto-refresh on?" and the combo can never disagree.
        self.auto_action = QAction("Auto-refresh", self, checkable=True, checked=True)
        self.auto_action.toggled.connect(self.set_auto_refresh)
        self._auto_ms = AUTO_REFRESH_MS  # the interval to come back to when it is switched on again
        self._global_auto_paused = False
        self.auto_interval = QComboBox()
        self.auto_interval.addItem("Off", 0)
        for label, ms in AUTO_REFRESH_CHOICES:
            self.auto_interval.addItem(label.replace("s", " s"), ms)
        self.auto_interval.setCurrentIndex(self.auto_interval.findData(AUTO_REFRESH_MS))
        self.auto_interval.setToolTip("How often the lists that update themselves reload (workloads and nodes by default; right-click "
                                      "any list to change that for it). Off stops every automatic reload: use Refresh.")
        self.auto_interval.setAccessibleName(f"Auto-refresh interval for {context}")
        self.auto_interval.currentIndexChanged.connect(self._auto_choice_changed)
        self.auto_action.toggled.connect(self._sync_auto_combo)
        bar.addWidget(QLabel(" Auto-refresh: "))
        bar.addWidget(self.auto_interval)
        self.read_only_label = QLabel(" 🔒 Read-only: changes are blocked ")  # symbol and words, never colour alone
        self.read_only_label.setStyleSheet(theme.warning_style())
        self.read_only_label.setToolTip("View > Read-only mode turns it off")
        self._read_only_action = bar.addWidget(self.read_only_label)
        self._read_only_action.setVisible(False)
        self.ns_combo.currentIndexChanged.connect(lambda _=None: self._load_permissions() if self._ready else None)
        self.ns_combo.activated.connect(lambda _=None: self.load_scoped())
        self._sync_ns_selector()

    def _auto_choice_changed(self, _index=None):
        """The user picked Off or an interval in the toolbar."""
        ms = self.auto_interval.currentData()
        if ms:
            self._auto_ms = ms
            self._auto_timer.setInterval(ms)  # before switching on, so the timer starts with the chosen interval
        self.auto_action.setChecked(bool(ms))

    def _sync_auto_combo(self, on):
        """The on/off state changed (the combo, or code): make the combo say the same."""
        wanted = self.auto_interval.findData(self._auto_ms if on else 0)
        if wanted >= 0 and wanted != self.auto_interval.currentIndex():
            blocker = QSignalBlocker(self.auto_interval)
            self.auto_interval.setCurrentIndex(wanted)
            del blocker

    def _sync_detail_dock_button(self, floating):
        action = "attach" if floating else "detach"
        verb = "Attach" if floating else "Detach"
        self.detail_dock_button.setIcon(action_icon(action))
        self.detail_dock_button.setToolTip(f"{verb} Details panel")
        self.detail_dock_button.setAccessibleName(f"{verb} Details panel")

    def createPopupMenu(self):
        """The right-click menu of the toolbar and dock title bars: only the docks (so a closed Details or Logs pane can be
        brought back). It must not offer the toolbar itself, which would let the Refresh and Auto-refresh controls be hidden."""
        menu = QMenu(self)
        for dock in (self.detail_dock, self.log_dock):
            menu.addAction(dock.toggleViewAction())
        return menu

    @property
    def kubeconfig(self):
        """Custom kubeconfig path this cluster was opened with (None = default); kubectl commands must use it too."""
        return getattr(self.service, "kubeconfig", None)

    def start(self):
        """Connect; called by the shell after it has hooked up the signals."""
        self.state.emit("connecting")
        self.message.emit(f"Connecting to {self.cluster_label()}…")
        # the plugins' variables for this cluster are asked here, on the GUI thread, and used for the sign-in helper only
        self._run(self.service.connect, lambda _: self._connected(), self.context, self.process_variables(),
                  on_error=self._connect_failed)

    def _build_views(self):
        T = ResourceTable
        self.ns_table = T([("Name", "name"), ("Status", "status"), ("Age", "age"), ("Labels", "labels")], "Namespace")
        self.pod_table = T(POD_COLUMNS, "Pod", customizable=True)
        self.node_table = T([("Name", "name"), ("Status", "status"), ("Roles", "roles"), ("Version", "version"),
                           ("IP", "ip"), ("Pods", "pods", lambda v: str(v) if v >= 0 else "--"), ("CPU (cores)", "cpu", lambda v: f"{v:.1f}"),
                             ("Memory (GiB)", "memory", lambda v: f"{v:.2f}"),
                             ("CPU used", "cpu_used", metric_format(lambda v: f"{v:.2f}")),
                             ("Mem used (GiB)", "mem_used", metric_format(lambda v: f"{v:.2f}")), ("Age", "age")], "Node",
                             customizable=True)
        self.rs_table = T([("Name", "name"), ("Namespace", "namespace"), ("Desired", "desired"), ("Current", "current"),
                           ("Ready", "ready"), ("Owner", "owner"), ("Age", "age")], "ReplicaSet")
        self.deploy_table = T([("Name", "name"), ("Namespace", "namespace"), ("Ready", "ready"),
                               ("Up-to-date", "up_to_date"), ("Available", "available"), ("Age", "age")], "Deployment")
        self.sts_table = T([("Name", "name"), ("Namespace", "namespace"), ("Ready", "ready"), ("Age", "age")], "StatefulSet")
        self.overview = OverviewView(CLUSTER_CARDS, context=self.context)
        self.overview.retry_requested.connect(lambda: self.load_view("overview"))
        self.wl_overview = OverviewView(WORKLOAD_CARDS)
        self._overview_namespace_pending = None
        self.overview.node_selected.connect(self._overview_node_selected)
        self.overview.node_open_requested.connect(lambda name: self.go_to("node", name))
        self.overview.namespace_open_requested.connect(self._overview_open_namespace)
        self.overview.action_requested.connect(self._overview_action)

        # navigator key -> (widget, tab title)
        self.views = {
            "overview": (self.overview, "Overview"), "workloads": (self.wl_overview, "Workloads"),
            "nodes": (self.node_table, "Nodes"), "namespaces": (self.ns_table, "Namespaces"),
            "pods": (self.pod_table, "Pods"), "deployments": (self.deploy_table, "Deployments"),
            "replicasets": (self.rs_table, "ReplicaSets"), "statefulsets": (self.sts_table, "StatefulSets"),
        }
        # navigator key -> (fetch(namespace) -> data, namespace_scoped, sink(data)); service methods are
        # looked up at call time so a swapped/faked service keeps working
        svc = lambda: self.service  # noqa: E731
        self.loaders = {
            "overview": (lambda ns: svc().overview_cluster(), False, self._overview_loaded),
            "workloads": (lambda ns: svc().overview_workloads(ns), True, self.wl_overview.set_data),
            "nodes": (lambda ns, **options: svc().list_nodes(**options), False, self._set_nodes),
            "namespaces": (lambda ns, **options: svc().list_namespaces(**options), False, self._set_namespaces),
            "pods": (lambda ns, **options: self._read_pods(ns, **options), True, self._pods_loaded),
            "deployments": (lambda ns, **options: svc().list_deployments(ns, **options), True, self.deploy_table.set_rows),
            "replicasets": (lambda ns, **options: svc().list_replicasets(ns, **options), True, self.rs_table.set_rows),
            "statefulsets": (lambda ns, **options: svc().list_statefulsets(ns, **options), True, self.sts_table.set_rows),
        }
        for spec in SPECS:
            table = T(spec.columns, spec.kind, editable=spec.editable)
            self.views[spec.key] = (table, spec.title)
            self.loaders[spec.key] = (
                lambda ns, k=spec.key, **options: svc().list_resource(k, ns, **options),
                spec.namespaced, table.set_rows)
        # Helm releases, from the labels of their storage Secrets (no release data is read for the list)
        helm = T(HELM_COLUMNS, "HelmRelease", editable=False)
        self.views["helm-releases"] = (helm, "Helm releases")
        self.loaders["helm-releases"] = (lambda ns: svc().list_helm_releases(ns), True, helm.set_rows)
        # Custom Resources > Groups: the CRDs' API groups, from the same list as Definitions
        groups = T(CRD_GROUP_COLUMNS, "CRDGroup", editable=False)
        self.views["crd-groups"] = (groups, "CRD groups")
        self.loaders["crd-groups"] = (lambda ns: crd_groups(svc().list_resource("crds", ns)), False, groups.set_rows)
        for key, (widget, title) in self.views.items():
            # Lists exist before their tabs are opened. Keep even unopened lists owned by this workspace.
            widget.setParent(self)
            widget.hide()
            widget.view_key = key
            if isinstance(widget, ResourceTable):
                widget.set_page_title(title)
                self._wire_api_filter(widget)

    def resource_tables(self):
        for widget, _ in self.views.values():
            yield from widget.tables() if isinstance(widget, OverviewView) else [widget]

    def _wire_api_filter(self, table):
        key = getattr(table, "view_key", "")
        supported = {"nodes", "namespaces", "pods", "deployments", "replicasets", "statefulsets", *SPEC_BY_KEY}
        if key not in supported and not key.startswith(("cr:", "node-pods:")):
            return
        table.api_filter_changed.connect(lambda _labels, _fields, k=key: self._server_filter_changed(k))

    def _server_filter_changed(self, key):
        # The selector change is debounced with the filter itself. If a list load is in flight,
        # load_view coalesces this into a pending reload using the newest selectors.
        if getattr(self, "_ready", False) and not self._closed and key in self.loaders:
            self.load_view(key)

    def _read_pods(self, namespace, **options):
        """The Pods list loader. A huge cluster gets its first page only (see PodPager); the rest comes with Load more."""
        if isinstance(namespace, tuple):  # several namespaces chosen (#525)
            return self._read_pods_many(namespace, **options)
        make = getattr(self.service, "pod_pager", None)
        if self.big and self.huge and make is not None:
            pager = make(namespace, **options)
            return _PodLoad(pager.next(), pager)
        return _PodLoad(self.service.list_pods(namespace, **options))

    def _read_pods_many(self, namespaces, **options):
        """Pods of several namespaces in one list (#525). Each namespace is read on its own: a refused or failing one is
        listed in `refused` and the rest still show. Rows keep their namespace, so the namespace column tells them apart.
        A huge cluster gets one pager per namespace (first page now, Load more continues them in turn)."""
        rows, refused, pagers = [], [], []
        make = getattr(self.service, "pod_pager", None)
        paged = self.big and self.huge and make is not None
        for namespace in namespaces:
            try:
                if paged:
                    pager = make(namespace, **options)
                    rows.extend(pager.next())
                    pagers.append(pager)
                else:
                    rows.extend(self.service.list_pods(namespace, **options))
            except Exception as error:  # one namespace must not hide the others; its reason is shown in the list's status
                refused.append((namespace, explain(str(error), "Pods")))
        return _PodLoad(rows, pager=_PagerSet(pagers) if paged else None, refused=tuple(refused))

    def _pods_loaded(self, result):
        # The serial-validated GUI sink owns both rows and pager; abandoned workers never publish shared state.
        self._pod_pager = result.pager
        self._pods_refused = result.refused
        self.pod_table.set_rows(result.rows)
        if result.refused:
            named = "; ".join(f"{ns} ({why.splitlines()[0] if why else 'not read'})" for ns, why in result.refused)
            self.message.emit(f"{self.cluster_label()} / Pods: not read: {named}")
        self._update_pod_paging()
        self._arm_pod_idle()

    def _watch_pod_input(self, table):
        """Count clicks, keys and the wheel in the Pods list (and typing in its filter) as activity for idle loading."""
        watcher = self._pod_input_filter = _InputFilter(self.note_pod_input, self)
        for target in (table.view, table.view.viewport(), table.filter):
            target.installEventFilter(watcher)

    def note_pod_input(self, *_args):
        """The user did something in the Pods list: idle loading waits for quiet again."""
        self._pod_last_input = monotonic()

    def _arm_pod_idle(self):
        """While pages remain, load the next one when the user has been idle for `pod_idle_s`."""
        pager = self._pod_pager
        if pager is not None and not pager.done and not self._closed:
            self._pod_idle_timer.start(int(self.pod_idle_s * 1000))

    def _load_more_when_idle(self):
        pager = self._pod_pager
        if pager is None or pager.done or self._closed:
            return
        if not self.pod_table.isVisible() or monotonic() - self._pod_last_input < self.pod_idle_s or getattr(pager, "busy", False):
            self._arm_pod_idle()  # in use, hidden or already loading: look again later
            return
        self.load_more_pods()

    def _update_pod_paging(self):
        """The Pods list's note: the namespaces that could not be read (#525), then how far the pager is."""
        notes, pager, refused = [], self._pod_pager, self._pods_refused
        if refused:
            names = ", ".join(ns for ns, _ in refused[:3]) + (f" and {len(refused) - 3} more" if len(refused) > 3 else "")
            why = (refused[0][1].splitlines() or ["no reason given"])[0].split(". ")[0][:80]  # the status bar has them all
            notes.append(f"not read: {names} ({why})")
        more = pager is not None and not pager.done
        if more:
            total = f" of {pager.total:,}" if pager.total else ""
            notes.append(f"showing the first {pager.loaded:,}{total} pods, loading more while you are idle; filter and sort "
                         "cover the loaded pods only (View > Search objects… searches them all)")
        elif pager is not None:
            notes.append(f"all {pager.loaded:,} pods loaded")
        self.pod_table.set_paging(" · ".join(notes), more)

    def load_more_pods(self):
        """Load more: the next page of pods, added to the list (a worker; a newer load of the list makes the answer stale)."""
        pager = self._pod_pager
        if self._closed or pager is None or pager.done or getattr(pager, "busy", False):
            return
        pager.busy = True
        serial = self._load_serial.get("pods", 0)
        self.pod_table.more_button.setEnabled(False)

        def got(rows):
            pager.busy = False
            if pager is self._pod_pager and not self._closed and self._load_serial.get("pods", 0) == serial:
                self.pod_table.append_rows(rows)
                self._update_pod_paging()
                self._arm_pod_idle()

        def failed(message):
            pager.busy = False
            if pager is not self._pod_pager or self._closed or self._load_serial.get("pods", 0) != serial:
                return
            self.pod_table.more_button.setEnabled(True)
            self.message.emit(f"{self.cluster_label()} / Pods: {message.splitlines()[0] if message else 'could not load more'}")

        self._run(pager.next, got, on_error=failed)

    def set_big(self, on):
        """Big-cluster mode (see `KubeService.set_big` and `big_clusters`): lighter reads, and the automatic reload waits the
        auto-refresh interval after the last refresh *finished* (not every N seconds), so slow loads never queue up."""
        self.big = on = bool(on)
        self._node_pods_timer.setInterval(NODE_PODS_BIG_REFRESH_MS if on else NODE_PODS_REFRESH_MS)  # recounting every pod is costly
        setter = getattr(self.service, "set_big", None)
        if setter is not None:
            setter(on)
        self.big_changed.emit(on)

    def _refresh_gap(self, key):
        """Seconds a view must wait before an automatic reload: the auto-refresh interval."""
        return self._auto_timer.interval() / 1000

    def _since_last(self, key):
        """Seconds since the view's last load started (small cluster: the timer's cadence) or, in big-cluster mode, finished."""
        when = (self._last_done if self.big else self._last_load).get(key)
        return float("inf") if when is None else self._clock() - when

    def _reload_when_due(self, key):
        """Big-cluster mode: one interval after a load finished, reload the view in front (if auto-refresh is still on)."""
        if self.big and not self._closed and self._showing():
            self.load_foreground()

    def _overview_loaded(self, data):
        counts = (data or {}).get("counts") or {}
        if self.big and counts.get("pods", 0) >= HUGE_PODS and not self.huge:
            self.huge = True  # from now on the Pods list is read in pages (and reloads only on request)
        if not self.big and big_clusters.looks_big(counts.get("nodes", 0), counts.get("pods", 0)):
            self.big_detected.emit(counts.get("nodes", 0), counts.get("pods", 0))
        if counts.get("by_phase"):
            self.message.emit(f"{self.cluster_label()}: {counts.get('pods', 0):,} pods, so the Overview counts them by phase (a crash-looping pod "
                              "still counts as running; Health check finds those)")
        self.overview.set_data(data)
        self.overview_updated.emit(data)
        if self.plugin_host is not None:  # plugins' cards (a total cost, say): computed when due, last values kept meanwhile
            self.plugin_host.refresh_overview(lambda: self.service.list_nodes())

    def _overview_node_selected(self, row):
        if row is not None:
            self._show_detail_row(self.node_table, row)

    def _overview_open_namespace(self, name):
        if self.set_namespace(name):
            self.open_view("pods")
            return
        self._overview_namespace_pending = name
        self.load_view("namespaces")

    def _overview_action(self, action):
        handlers = {
            "refresh": lambda: self.load_view("overview"),
            "workloads": lambda: self.open_view("workloads"),
            "nodes": lambda: self.open_view("nodes"),
            "namespaces": lambda: self.open_view("namespaces"),
            "events": lambda: self.open_view("events"),
            "capacity": self.show_capacity,
            "health": self.show_health,
            "permissions": self.show_permissions,
        }
        handler = handlers.get(action)
        if handler:
            handler()

    def _apply_plugin_overview(self):
        self.overview.set_plugin_cards(self.plugin_host.overview_cards())
        self.overview.set_plugin_values(self.plugin_host.overview_values())

    def _wire_table_actions(self, widget):
        widget.bulk_requested.connect(self.bulk_action)
        widget.edit_requested.connect(self.edit_resource)
        widget.scale_requested.connect(self.scale_resource)
        widget.restart_requested.connect(self.restart_resource)
        widget.workload_requested.connect(self.workload_action)
        widget.history_requested.connect(self.show_rollout_history)
        widget.compare_requested.connect(self.compare_objects)
        widget.metrics_requested.connect(self.show_metrics)
        widget.metrics_query_requested.connect(self.show_metrics_query)
        widget.metrics_many_requested.connect(self.show_metrics_many)
        widget.duplicate_requested.connect(self.copy_resource)
        widget.multi_logs_requested.connect(self.multi_logs)
        widget.rbac_requested.connect(lambda kind, row: self.show_rbac(subject=("ServiceAccount", row.name, row.namespace)))
        widget.goto_requested.connect(self.go_to)
        widget.port_forward_requested.connect(self.start_port_forward)
        widget.copy_files_requested.connect(self.copy_files)
        widget.action_requested.connect({"Node": self.node_action, "Namespace": self._namespace_action,
                                         "CustomResourceDefinition": self._crd_action, "CRDGroup": self._crd_action,
                                         "HelmRelease": self._helm_action, "CronJob": self._cronjob_action,
                                         "PersistentVolumeClaim": lambda _action, row: self.browse_claim(row),
                                         **{k: (lambda _action, row, k=k: self.delete_resource(k, row))
                                            for k in DELETABLE_KINDS if k != "CustomResourceDefinition"}}.get(
                                             widget.kind, self.pod_action))  # CRDs: their own action (open, delete)

    def _wire_workload_navigation(self, table):
        if table.kind == "Pod" or table.kind in workload_navigation.CHILD_KIND:
            table.workload_navigation_enabled = True
            table.workload_navigation_requested.connect(self.open_workload_navigation)

    def _hook_table(self, table):
        table.selection_count_changed.connect(lambda count, t=table: self._show_detail_row(t, None) if count > 1 else None)
        self._hook_table_plugins(table)

    def _hook_table_plugins(self, table):
        """Let plugins add columns to this table (only the customizable lists, not the Overview's drill-downs) and
        ask them for values whenever rows arrive."""
        if self.plugin_host is None or table.customize_button is None or getattr(table, "_plugin_hooked", False):
            return
        table._plugin_hooked = True
        table.set_extra_columns(self.plugins.columns_for(table.kind))
        table.set_plugin_presets(self.plugins.presets_for(table.kind))
        table.rows_incoming.connect(lambda rows, t=table: self.plugin_host.apply(t.kind, rows))
        table.rows_set.connect(lambda rows, t=table: self._plugin_rows_loaded(t.kind, preferred=t))
        table.plugin_actions = self.plugin_runner.offered  # right-click entries plugins add
        table.plugin_action_requested.connect(
            lambda plugin_id, key, rows, t=table: self.plugin_runner.run(plugin_id, key, rows, t.kind))

    def _show_detail_row(self, table, row):
        count = len(table.selected_rows()) if table is not None else 0
        if count > 1:  # several rows: no single-object actions in Details (#503)
            self._detail_row = None
            self.detail.show_many(count)
            self._fit_details_to_tab(empty=False)
            return
        if row is None:
            self._detail_row = None
            self.detail.clear_row()
            self._fit_details_to_tab(empty=True)
            return
        self._detail_row = row
        self.detail.show_row(row)
        self._fit_details_to_tab(empty=False)
        self.detail.set_object_actions(table.row_actions(row))
        if table.kind == "Secret" and not getattr(row, "secret_loaded", True):
            # the list only had its metadata: show what is known, then the whole Secret once it is read (if still selected)
            self._load_secret(row, lambda loaded, t=table: self._show_detail_row(t, loaded) if self._detail_row is loaded else None)

    def _load_secret(self, row, then):
        """A Secret from the list has only its metadata: read the whole object in the background, copy it into `row`, then call
        `then(row)`. A failed read is shown in the status line and `then` is not called."""
        def loaded(full, r=row):
            r.raw, r.type, r.keys = full.raw, full.type, full.keys
            r.expires, r.subject, r.secret_data, r.secret_loaded = full.expires, full.subject, full.secret_data, True
            then(r)
        self._run(self.service.read_secret, loaded, row.namespace, row.name,
                  on_error=lambda msg: self.message.emit(f"Could not read the Secret {row.name}: {msg}"))


    def _sync_details_to_tab(self, widget):
        """Show the active resource tab's current selection, or its clear empty state."""
        tables = widget.tables() if isinstance(widget, OverviewView) else ([widget] if isinstance(widget, ResourceTable) else [])
        for table in tables:
            row = table.current_row()
            if row is None:
                rows = table.selected_rows()
                row = rows[0] if rows else None
            if row is not None:
                self._show_detail_row(table, row)
                return
        node = self.overview.selected_node() if widget is self.overview else None
        if node is not None:  # a node picked in the dashboard's node table
            self._overview_node_selected(node)
            return
        self.detail.clear_row()
        self._fit_details_to_tab(empty=True)

    def _details_chosen(self, *_):
        """The user showed or hid Details themselves: that choice wins over the Overview's automatic hide (#822)."""
        self._details_auto_hidden = False

    def _close_details(self):
        self._details_chosen()
        self.detail_dock.hide()

    def _fit_details_to_tab(self, empty):
        """#822: the cluster Overview with nothing selected hides a docked Details panel, so the dashboard gets the width;
        another tab or a selection brings it back. Only a hide made here is undone: a panel the user closed (its ×, Panes,
        the dock menu) stays closed, and a floating one is left alone."""
        dock = self.detail_dock
        overview = getattr(self, "overview", None)  # tabs can change while the workspace is still being built
        idle = empty and overview is not None and self.tabs.currentWidget() is overview and not dock.isFloating()
        if idle and not dock.isHidden():
            self._details_auto_hidden = True
            dock.hide()
        elif not idle and self._details_auto_hidden:
            self._details_auto_hidden = False
            dock.show()

    def _show_log_dock(self):
        """Reveal Logs/activity at a restrained default size once, then respect the user's sizing."""
        was_hidden = not self.log_dock.isVisible()
        self.log_dock.show()
        if was_hidden and not self._log_dock_sized:
            self.resizeDocks([self.log_dock], [max(100, int(self.height() * 0.28))], Qt.Vertical)
            self._log_dock_sized = True

    def _hooked_tables(self):
        return [t for t in self.resource_tables() if getattr(t, "_plugin_hooked", False)]

    def _plugins_changed(self):
        """A plugin was enabled, disabled or reconfigured: update the columns and ask for the values."""
        for table in self._hooked_tables():
            table.set_extra_columns(self.plugins.columns_for(table.kind))
            table.set_plugin_presets(self.plugins.presets_for(table.kind))
            self.plugin_host.rows_loaded(table.kind, table.model.rows, source=table)
        self._plugins_updated(None)
        self._apply_plugin_overview()  # cards of a plugin that was disabled go, those of one enabled come with the next load
        if self._ready:  # connected: compute the cards now if due (a settings change makes them due)
            self.plugin_host.refresh_overview(lambda: self.service.list_nodes())

    def _plugin_rows_loaded(self, kind, preferred=None):
        # One snapshot across tables of this kind, with one entry per resource key.
        rows = {}
        tables = self._hooked_tables()
        if preferred is not None:
            self._plugin_rows_epoch = getattr(self, "_plugin_rows_epoch", 0) + 1
            preferred._plugin_rows_epoch = self._plugin_rows_epoch
        tables.sort(key=lambda table: getattr(table, "_plugin_rows_epoch", 0))
        for table in tables:
            if table.kind == kind:
                for row in table.model.rows:
                    rows[(getattr(row, "namespace", ""), row.name)] = row
        self.plugin_host.rows_loaded(kind, list(rows.values()))

    def _retry_plugin(self, plugin_id):
        if self._closed or not self._ready:
            return
        self.plugin_host.retry(plugin_id)
        for kind in {table.kind for table in self._hooked_tables()}:
            self._plugin_rows_loaded(kind)
        self.plugin_host.end_retry_dispatch(plugin_id)
        self.plugin_host.refresh_overview(lambda: self.service.list_nodes())

    def _plugins_updated(self, kind):
        for table in self._hooked_tables():
            if kind is None or table.kind == kind:
                self.plugin_host.apply(table.kind, table.model.rows)
                table.model.refresh_plugin_columns()

    def apply_label_columns(self):
        for table in self.resource_tables():
            table.set_label_columns(self.label_settings.labels(table.kind), self.label_settings.headers(table.kind),
                                    self.label_settings.layout(table.kind), self.label_settings.annotations(table.kind),
                                    self.label_settings.annotation_headers(table.kind))

    # ---- views / tabs -------------------------------------------------
    def _show_view(self, key):
        widget, title = self.views[key]
        idx = self.tabs.indexOf(widget)
        if idx < 0:
            idx = self.tabs.addTab(widget, title)
        self.tabs.setCurrentIndex(idx)
        self.view_opened.emit(key)

    def _close_view(self, index):
        widget = self.tabs.widget(index)
        self.tabs.removeTab(index)
        key = getattr(widget, "view_key", "")
        self._deferred_views.discard(key)
        if key.startswith("workload-navigation:"):
            self.views.pop(key)
            self.loaders.pop(key)
            self._loads.pop(key, None)
            self._load_serial.pop(key, None)
            self._last_load.pop(key, None)
            self._last_done.pop(key, None)
            self._loading.discard(key)
            self._pending_loads.discard(key)
            widget.deleteLater()

    def _sync_ns_selector(self):
        """Show the namespace selector only while the foreground view is scoped by namespace."""
        key = self.foreground_key()
        scoped = key not in self.loaders or self.loaders[key][1]
        for action in getattr(self, "_ns_actions", ()):
            action.setVisible(scoped)

    def _on_tab_changed(self, index):
        if index >= 0:
            widget = self.tabs.widget(index)
            if hasattr(self, "scope_breadcrumb"):
                self.scope_breadcrumb.setText(f"{self.display_name}  /  {self.tabs.tabText(index)}")  # the alias, as in the tab (#500)
            self.view_opened.emit(widget.view_key)
            self._sync_ns_selector()
            self._sync_details_to_tab(widget)
            if not self._opening:
                key = widget.view_key
                if self._ready and key in self._deferred_views:
                    self.load_view(key)  # a restored tab needs its first load even when auto-refresh is off
                else:
                    self.load_foreground()
            self._sync_watch()
        else:
            self.detail.clear_row()
            self._fit_details_to_tab(empty=True)

    def open_view(self, key, *, reload=False, load=True):
        if key.startswith("crd-group:") and key not in self.views:  # a navigator sub item: its tab is made on first use
            self.open_crd_group(key.partition(":")[2])
            return
        self._opening = True  # open_view loads the view itself; don't also load from the tab-change signal
        try:
            self._show_view(key)
        finally:
            self._opening = False
        if not load:
            if key not in self._last_load:
                self._deferred_views.add(key)
        elif reload or not (self.is_manual(key) and key in self._last_load and not self._stale_scope(key)):
            self.load_view(key)

    def static_view_keys(self):
        """The open views that can be opened again after a restart: the fixed ones, not a single object's tab (#501)."""
        keys = [self.tabs.widget(i).view_key for i in range(self.tabs.count())
                if getattr(self.tabs.widget(i), "view_key", None)]
        return [key for key in keys if ":" not in key]

    def foreground_key(self):
        widget = self.tabs.currentWidget()
        return getattr(widget, "view_key", None)

    def is_manual(self, key):
        """True when the list `key` reloads only on request (see refresh_policy): no timer, no watch, no reload when its tab
        comes to the front; the toolbar Refresh and the list's right-click Refresh still work."""
        if key == "pods" and self.big and self.huge and "pods" not in self.refresh_settings.overrides():
            return True  # reloading would throw away the pages the user loaded
        return key.startswith("workload-navigation:") or is_manual(key, self.refresh_settings.overrides())

    def _wire_pod_list_extras(self, table):
        """The usage, log and compare entries of a Pod list (node pods tab, pending pods on the overview)."""
        table.metrics_requested.connect(self.show_metrics)
        table.metrics_query_requested.connect(self.show_metrics_query)
        table.metrics_many_requested.connect(self.show_metrics_many)
        table.multi_logs_requested.connect(self.multi_logs)
        table.compare_requested.connect(self.compare_objects)

    def _wire_refresh(self, table):
        """Give a list its right-click Refresh and Refresh automatically entries and the manual-refresh note."""
        key = getattr(table, "view_key", None)
        if key is None or key not in self.loaders or table.refresh_mode is not None:
            return
        table.refresh_mode = lambda k=key: self.is_manual(k)
        table.refresh_requested.connect(lambda k=key: self.load_view(k))
        table.permissions_requested.connect(self.show_permissions)
        table.refresh_mode_requested.connect(lambda auto, k=key, t=table: self.set_manual_refresh(k, not auto, t))

    def set_manual_refresh(self, key, manual, table=None):
        """Right-click > Refresh automatically on a list: choose whether it reloads by itself, and remember the choice. A save
        error is shown and the list keeps its mode."""
        try:
            self.refresh_settings.set_manual(key, manual)
        except OSError as e:
            QMessageBox.warning(self, "Refresh setting", str(e))
            return False
        if table is not None:
            table.show_status()
        self._sync_watch()  # a list that became automatic gets its watch, a manual one loses it
        if not manual:
            self.load_foreground()
        return True

    def _stale_scope(self, key):
        """True when the list `key` was loaded for another namespace than the one chosen now: what it shows is for a scope the
        user has left, whether or not the list reloads by itself."""
        if key not in self._loads or key not in self.loaders:
            return False
        ns = self.namespace()
        return self._loads[key] != (None if (not self.loaders[key][1] or ns == ALL_NS) else ns)

    def load_foreground(self):
        """Reload only the tab the user is looking at (no-op before connecting, after shutdown or while it loads). A list that
        reloads only on request is left alone, unless it shows another namespace than the one chosen now."""
        key = self.foreground_key()
        if (self._ready and not self._closed and self.auto_action.isChecked()
                and key in self.loaders and key not in self._loading and (not self.is_manual(key) or self._stale_scope(key))):
            if self.big and self._since_last(key) < self._refresh_gap(key) - 0.5:
                return  # big cluster: wait the interval after the last refresh finished
            self.load_view(key)

    def _showing(self):
        return self.isVisible() and not self.window().isMinimized()

    def _auto_refresh(self):
        # skip while this cluster's tab is hidden behind another one, or the window is minimized
        if self._showing():
            self.load_foreground()
        self._sync_watch()  # also notices a window that was minimized or restored

    def _sync_watch(self):
        """Keep change watches running for the foreground view only (and none while hidden, off or closed)."""
        wanted = None
        if self._ready and not self._closed and self.auto_action.isChecked() and self._showing():
            key = self.foreground_key()
            if key in self.loaders and not self.is_manual(key):
                ns = self.namespace()
                wanted = (key, None if (not self.loaders[key][1] or ns == ALL_NS) else ns)
        if wanted == self._watched:
            return
        self._stop_watchers()
        self._watched = wanted
        targets = getattr(self.service, "watch_targets", None)
        if wanted is None or targets is None:
            return
        try:
            found = targets(*wanted)
        except Exception:
            return  # not watchable: the periodic reload covers it
        watch_changes = getattr(self.service, "watch_changes_for_view", self.service.watch_changes)
        for fn, args in found:
            watcher = ChangeWatcher(lambda stop, f=fn, a=args: watch_changes(f, a, stop))
            watcher.changed.connect(self._watch_timer.start)
            self._watchers.append(watcher)
            watcher.start()

    def _stop_watchers(self):
        for watcher in self._watchers:
            watcher.stop()
        self._watchers.clear()
        self._watched = None
        self._watch_timer.stop()
        self._watch_late.stop()

    def _watch_reload(self):
        key = self.foreground_key()
        if self._watched and self._watched[0] == key and not self._closed:
            # A busy cluster changes all the time: a change reloads the list at once, but never more often than the
            # refresh interval (10 s by default), so the list does not flicker faster than the user asked for.
            wait = self._refresh_gap(key) - self._since_last(key)
            if wait > 0:
                self._watch_late.start(int(wait * 1000) + 1)
                return
            self.load_view(key)  # coalesces with a load that is already running

    def set_auto_refresh(self, enabled):
        """Toolbar toggle: switches the periodic reload (and the change watches) on or off."""
        if enabled and self._global_auto_paused:
            blocker = QSignalBlocker(self.auto_action)
            self.auto_action.setChecked(False)
            del blocker
            self._sync_auto_combo(False)
            enabled = False
        if enabled and self._ready and not self._closed:
            self._auto_timer.start()
            self._node_pods_timer.start()
            self.load_foreground()
        else:
            self._auto_timer.stop()
            self._node_pods_timer.stop()
        self._sync_watch()

    def set_global_auto_paused(self, paused):
        """Freeze this workspace's auto-refresh while the shell has paused all clusters."""
        self._global_auto_paused = bool(paused)
        self.auto_interval.setEnabled(not paused)
        if paused:
            self.auto_interval.setToolTip("Auto-refresh is paused globally. Use View > Settings > Auto-refresh across clusters to resume.")
            blocker = QSignalBlocker(self.auto_action)
            self.auto_action.setChecked(False)
            del blocker
            self._sync_auto_combo(False)
            self.set_auto_refresh(False)
        else:
            self.auto_interval.setToolTip("How often the lists that update themselves reload (workloads and nodes by default; right-click "
                                          "any list to change that for it). Off stops every automatic reload: use Refresh.")

    def apply_auto_refresh_state(self, enabled, interval_ms):
        """Restore this cluster's saved global-pause state without losing its chosen interval."""
        self._auto_ms = max(5_000, int(interval_ms))
        self._auto_timer.setInterval(self._auto_ms)
        self.set_global_auto_paused(False)
        blocker = QSignalBlocker(self.auto_action)
        self.auto_action.setChecked(bool(enabled))
        del blocker
        self._sync_auto_combo(bool(enabled))
        self.set_auto_refresh(bool(enabled))

    # ---- pods per node ----------------------------------------------------------
    # Every node is counted once when the list first loads (one pass over all pods). After that, rows are recounted
    # as they come into sight, and everything is recounted every minute while auto-refresh is on.
    def _set_nodes(self, rows):
        for r in rows:
            r.pods = self._node_pods.get(r.name, -1)
        self.node_table.set_rows(rows)
        for name, (bar, _) in self._node_bars.items():  # a real load: a node that is missing has been deleted
            bar.set_row(self._node_row(name))
        if any(r.name not in self._node_pods for r in rows):  # first load, or a node that just joined
            self._count_node_pods(None)

    def _count_node_pods(self, names):
        """Count pods for `names` (one small query each), or for every node when names is None (one pass)."""
        method = getattr(self.service, "all_node_pod_counts" if names is None else "node_pod_counts", None)
        if self._closed or not self._ready or method is None:
            return
        if self._node_pods_busy:
            if names is None:
                self._node_pods_all_again = True  # a full count is still wanted when the current one ends
            return
        self._node_pods_busy = True
        known = [r.name for r in self.node_table.model.rows]
        self._run((method if names is None else (lambda: method(names))),
                  lambda counts: self._node_pods_done(counts, names is None, known),
                  on_error=lambda _msg: self._node_pods_done({}, False, known))

    def _node_pods_done(self, counts, full, known):
        self._node_pods_busy = False
        if full:  # nodes without any pod are absent from the pass, so they count as zero
            counts = {name: counts.get(name, 0) for name in known}
        now = monotonic()
        self._node_pods.update(counts)
        self._node_pods_at.update(dict.fromkeys(counts, now))
        for r in self.node_table.model.rows:
            if r.name in counts:
                r.pods = counts[r.name]
        self.node_table.model.refresh_column("pods")
        if self._node_pods_all_again:
            self._node_pods_all_again = False
            self._count_node_pods(None)

    def _update_node_pods(self):
        """Rows came into sight (scroll, filter, sort, resize): recount the ones not counted lately."""
        if self._closed or not self._ready or not self.node_table.isVisible():
            return
        now = monotonic()
        names = [r.name for r in self.node_table.visible_rows()
                 if now - self._node_pods_at.get(r.name, float("-inf")) > NODE_PODS_TTL_S]
        if names:
            self._count_node_pods(names)

    def _refresh_all_node_pods(self):
        """Minute tick: recount every node in the background (auto-refresh on, cluster showing, nodes loaded)."""
        if self.auto_action.isChecked() and self._showing() and self.node_table.model.rows:
            self._count_node_pods(None)

    def _crd_action(self, action, row):
        if action == "open-crd":
            self.open_custom_resources(row)
        elif action == "open-crd-group":
            self.open_crd_group(row.name)
        elif action == "delete":
            self.delete_resource("CustomResourceDefinition", row)  # one at a time: each one lists its objects first

    def _helm_action(self, action, row):
        if action == "helm-details":
            self.show_helm_release(row)
        elif action == "helm-uninstall":
            self.uninstall_helm_release(row)

    def show_helm_release(self, row):
        """Details and history of a Helm release (reads that release's few storage Secrets in the background). Looking is
        allowed on a read-only cluster; values stay hidden in the dialog until the user shows them."""
        self.message.emit(f"{self.cluster_label()}: reading Helm release {row.name}…")
        self._run(self.service.helm_release, lambda data: self._helm_ready(row, data), row.namespace, row.name)

    def helm_dialog(self, row, data):
        dialog = HelmReleaseDialog(self.context, data, can_change=not self.read_only, parent=self)
        dialog.uninstall_requested.connect(lambda: self.uninstall_helm_release(row, dialog))
        return dialog

    def _helm_ready(self, row, data):
        dialog = self.helm_dialog(row, data)
        dialog.exec()
        dialog.deleteLater()

    def uninstall_helm_release(self, row, dialog=None):
        """Uninstall a release with `helm uninstall` (the helm command must be installed): Yes/No (default No) first, never on a
        read-only cluster. The release's Kubernetes objects are removed by Helm, not by Klotse."""
        if not self._writable("uninstall Helm releases"):
            return
        try:
            argv = helm_uninstall_args(self.context, row.namespace, row.name, self.kubeconfig)
        except HelmError as e:
            self._on_error(str(e))
            return
        if confirm.verb_question(dialog or self, "Uninstall release", f"Cluster: {self.cluster_label()}\nUninstall Helm release "
                                f"{row.namespace}/{row.name}?\n\nHelm removes every object the release created, and its history "
                                "unless it keeps it. This runs the helm command on this computer.",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb="Uninstall") != QMessageBox.Yes:
            return

        if (row.namespace, row.name) in self._helm_running:
            return
        self._helm_running.add((row.namespace, row.name))
        self.record_change("helm uninstall", f"{row.namespace}/{row.name}")
        env = environment(self.process_variables())  # asked here, on the GUI thread

        def run():
            flags = {"creationflags": 0x08000000} if sys.platform == "win32" else {}  # no console window flashing up
            try:
                done = self.helm_runner(argv, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL, env=env, **flags)  # no console: see remote_files
            except FileNotFoundError:
                raise RuntimeError("The helm command was not found. Install Helm and make sure it is on the PATH.") from None
            except subprocess.TimeoutExpired:
                raise RuntimeError("helm uninstall did not finish within 5 minutes.") from None
            if done.returncode != 0:
                lines = (done.stderr or done.stdout or "helm failed").strip().splitlines()
                raise RuntimeError(lines[-1] if lines else "helm failed")
            return (done.stdout or "").strip()

        self.message.emit(f"{self.cluster_label()}: uninstalling Helm release {row.name}…")
        def finished():
            self._helm_running.discard((row.namespace, row.name))

        self._run(run, lambda out: (finished(), self._helm_uninstalled(row, dialog)),
                  on_error=lambda msg: (finished(), dialog.show_status(f"✖ {msg}") if dialog is not None else None))

    def _helm_uninstalled(self, row, dialog):
        self.message.emit(f"{self.cluster_label()}: uninstalled Helm release {row.name}")
        if dialog is not None:
            dialog.accept()
        self.refresh()

    def _find_crd_groups(self):
        """Ask (in the background, quietly, metadata only) which API groups the CRDs belong to, for the sub items of Custom
        Resources > Groups in the navigator."""
        find = getattr(self.service, "crd_group_names", None)
        if find is not None:
            self._run(find, self._crd_groups_found, on_error=lambda _msg: None)

    def _crd_groups_found(self, groups):
        entries = [(f"crd-group:{group}", group, f"{count} CRD{'s' if count != 1 else ''}") for group, count in (groups or {}).items()]
        if entries:
            self.crd_groups_found.emit(entries)

    def open_crd_group(self, group):
        """Open (or focus) a tab with the CRDs of one API group (double-click on a row of Custom Resources > Groups); from
        there a CRD opens its instances like in Definitions."""
        key = f"crd-group:{group}"
        if key not in self.views:
            table = ResourceTable(SPEC_BY_KEY["crds"].columns, "CustomResourceDefinition", editable=False)
            table.set_page_title(f"CRDs: {group or '(core)'}")
            table.view_key = key
            table.selected.connect(lambda row, t=table: self._show_detail_row(t, row))
            table.action_requested.connect(self._crd_action)
            self.views[key] = (table, f"CRDs: {group or '(core)'}")
            self.loaders[key] = (lambda ns, **options: [c for c in self.service.list_resource("crds", ns, **options) if (c.group or "") == group],
                                 False, table.set_rows)
            self._wire_api_filter(table)
            self._wire_refresh(table)
        self.open_view(key)

    def open_custom_resources(self, crd):
        """Open (or focus) a tab listing the instances of a custom resource definition."""
        self.open_view(self._custom_view(crd.group, crd.version, crd.plural, crd.kind, crd.scope == "Namespaced"))

    def _custom_view(self, group, version, plural, kind, namespaced):
        """Register (once) the read-only list of one custom resource's instances and return its view key; the CRD list and
        the Karpenter group in the navigator share it, so both open the same tab."""
        key = f"cr:{plural}.{group}"
        if key not in self.views:
            special = custom_columns(group, kind)  # e.g. Karpenter's NodePool and NodeClaim
            columns = special or ([("Name", "name")] + ([("Namespace", "namespace")] if namespaced else []) + [("Age", "age")])
            editable = gateway_api.is_gateway_group(group)
            table = ResourceTable(columns, kind if editable else "CustomResource", editable=editable, customizable=False)
            table.setParent(self)
            table.hide()
            table.set_page_title(kind)
            table.view_key = key
            if editable:  # the Gateway API kinds: Edit… as YAML, New…, Delete…
                self._custom_kinds[kind] = (group, version, plural, namespaced)
                table.deletable = True
                table.edit_requested.connect(self.edit_resource)
                table.bulk_requested.connect(self.bulk_action)
                table.action_requested.connect(lambda action, row, k=kind: self.delete_resource(k, row) if action == "delete" else None)
                table.enable_new()
                table.new_requested.connect(lambda *_a, k=kind: self.create_resource(k))
            table.selected.connect(lambda row, t=table: self._show_detail_row(t, row))
            table.goto_requested.connect(self.go_to)
            self.views[key] = (table, f"{kind}")
            if special:
                load = lambda ns, **options: self.service.list_custom_objects(group, version, plural, namespaced, ns, kind,
                                                                    **options)
            else:
                load = lambda ns, **options: self.service.list_custom_objects(group, version, plural, namespaced, ns,
                                                                    **options)
            self.loaders[key] = (load, namespaced, table.set_rows)
            self._wire_api_filter(table)
            self._wire_refresh(table)
        return key

    @staticmethod
    def plural_label(kind):
        """'NodePool' -> 'NodePools', 'EC2NodeClass' -> 'EC2NodeClasses'."""
        return plural_label(kind)

    def _find_karpenter(self):
        """Ask (in the background, quietly) whether the cluster runs Karpenter; if it does the navigator gets a Karpenter
        group with one list per kind it serves: NodePools, NodeClaims and the provider's node classes."""
        find = getattr(self.service, "karpenter_resources", None)
        if find is not None:
            self._run(find, self._karpenter_found, on_error=lambda _msg: None)

    def _find_gateway(self):
        """Ask (in the background, quietly) whether the cluster serves the Gateway API; if it does the navigator gets a Gateway API
        group with a list per kind: GatewayClasses, Gateways, HTTPRoutes and so on."""
        find = getattr(self.service, "gateway_resources", None)
        if find is not None:
            self._run(find, self._gateway_found, on_error=lambda _msg: None)

    def _gateway_found(self, resources):
        entries = [(self._custom_view(r.group, r.version, r.name, r.kind, r.namespaced), self.plural_label(r.kind))
                   for r in resources or []]
        if entries:
            self.gateway_found.emit(entries)

    def _karpenter_found(self, resources):
        entries = [(self._custom_view(r.group, r.version, r.name, r.kind, r.namespaced), self.plural_label(r.kind))
                   for r in resources or []]
        if entries:
            self.karpenter_found.emit(entries)

    def go_to(self, what, name):
        """A row's right-click 'Go to node ...' / 'Go to namespace ...': take the user there. A node opens that node's own tab
        (its action bar and the pods running on it, with the node in Details), like double-clicking it in the Nodes list; a
        namespace scopes the toolbar to it and opens its pods, like double-clicking it in the Namespaces list."""
        if what == "node":
            row = self._node_row(name)
            self.open_node_pods(name, row)
            if row is not None:
                self._show_detail_row(self.node_table, row)
            else:  # the Nodes list was never loaded: load it, and the tab's action bar fills in when it arrives
                self.load_view("nodes")
        elif what == "namespace":
            if self.set_namespace(name):
                self.open_view("pods")
            else:
                self.message.emit(f"{self.cluster_label()}: namespace {name} is not in the list (refresh and try again)")

    def _namespace_action(self, action, row):
        if action == "open-namespace":  # double-click / "Show pods": scope the toolbar to it and open its pods
            self.set_namespace(row.name)
            self.open_view("pods")
        elif action == "diagnostics":
            self.export_diagnostics(row.name)

    def showEvent(self, event):
        super().showEvent(event)
        if self._ready:  # this cluster's tab just came to the front
            self.load_foreground()
            self._sync_watch()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._sync_watch()

    def open_keys(self):
        return [self.tabs.widget(i).view_key for i in range(self.tabs.count())]

    def load_view(self, key):
        if self._closed:
            return
        self._deferred_views.discard(key)
        fetch, scoped, sink = self.loaders[key]
        widget = self.views[key][0]
        api_options = {}
        if isinstance(widget, ResourceTable) and not key.startswith("workload-navigation:"):
            api_options = widget.api_filter_options()
        if api_options:
            fetch = lambda ns, f=fetch, options=api_options: f(ns, **options)
        chosen = self.namespaces()
        if key == "pods" and scoped and len(chosen) > 1:
            namespace = chosen  # several namespaces (#525): the Pods loader reads each one
        else:
            namespace = None if (not scoped or chosen == (ALL_NS,)) else chosen[0]
        previous = self._loads.get(key, namespace)
        self._loads[key] = namespace
        if key in self._loading:
            if previous == namespace:  # the same request is already running: coalesce repeated refreshes
                self._pending_loads.add(key)
                return
            # The namespace changed mid-load: abandon the running request (it cannot be cancelled, but its result
            # is ignored, see the serial below) and start over now instead of waiting for it to finish.
            self._pending_loads.discard(key)
        serial = self._load_serial[key] = self._load_serial.get(key, 0) + 1
        if key == "pods":
            # Until this first page is accepted, no pager from the old scope may be used (even if this request fails).
            self._pod_pager = None
            self._pod_idle_timer.stop()
            if previous != namespace:  # a reload of the same scope keeps the note: its rows stay up, also if it fails
                self._pods_refused = ()
            self._update_pod_paging()
        self._loading.add(key)
        title = self.views[key][1]
        table = widget if isinstance(widget, (ResourceTable, OverviewView)) else None  # both show loading and errors
        if table is not None:
            table.set_loading()
        started = perf_counter()
        self._last_load[key] = self._clock()
        self.message.emit(f"{self.cluster_label()} / {title}: Loading…")

        def finished(data, error=False):
            if self._load_serial.get(key) != serial or self.views[key][0] is not widget:
                return
            self._loading.discard(key)
            if self._closed:
                return
            self._last_done[key] = self._clock()
            if self.big and self.auto_action.isChecked() and not self.is_manual(key):
                timer = self._reload_timers.get(key)
                if timer is None:  # one single-shot timer per view, owned by this workspace (so it dies with it)
                    timer = self._reload_timers[key] = QTimer(self, singleShot=True)
                    timer.timeout.connect(lambda k=key: self._reload_when_due(k))
                timer.start(int(self._refresh_gap(key) * 1000) + 100)  # restarted by every finished load
            if self._loads[key] == namespace:
                if error:
                    data = describe(data)[1] if key.startswith("workload-navigation:owner:") else explain(data, title)
                    if table is not None:
                        table.set_error(data)
                    self.message.emit(f"{self.cluster_label()} / {title}: {data.splitlines()[0] if data else ''}")
                else:
                    sink(data)
                    rows = data.rows if isinstance(data, _PodLoad) else data
                    count = f"{len(rows):,} rows" if isinstance(rows, list) else "loaded"
                    self.message.emit(f"{self.cluster_label()} / {title}: {count}")  # no timing: it stayed on the status bar (#497)
            if key in self._pending_loads:
                self._pending_loads.discard(key)
                self.load_view(key)

        self._run(fetch, finished, namespace, on_error=lambda m: finished(m, error=True))

    def open_logs(self, row, containers, container=None):
        key = (row.namespace, row.name, container) if container else (row.namespace, row.name)
        for i in range(self.log_tabs.count()):
            if getattr(self.log_tabs.widget(i), "key", None) == key:
                self.log_tabs.setCurrentIndex(i)
                break
        else:
            view = LogView(self.service, row.namespace, row.name, containers, initial_container=container)
            view.key = key
            title = f"Logs: {row.name}/{container}" if container else f"Logs: {row.name}"
            self.log_tabs.setCurrentIndex(self.log_tabs.addTab(view, title))
        self._show_log_dock()

    def multi_logs(self, kind, what):
        """Right-click > Logs of all pods… (a workload or Service: its selector; or several selected Pods): one tab with the
        lines of every pod, prefixed with [pod/container]. Looking only, so read-only mode allows it."""
        if kind == "CronJob":
            namespace, name = what.namespace, what.name
            uid = ((what.raw or {}).get("metadata") or {}).get("uid", "")
            title = f"CronJob {name}"
            lookup = lambda: self.service.cronjob_pods(namespace, name, uid)

            def found(pods):
                if not pods:
                    QMessageBox.information(self, "CronJob logs", f"No pods remain for CronJob {namespace}/{name}. "
                                            "Its Jobs may not have run yet, or their Jobs/pods may have been cleaned up.")
                    return
                initial = [pods]

                def resolve(_text):
                    current = initial.pop() if initial else lookup()
                    return [(n, c) for n, c, _phase in current]

                self.open_multi_logs(title, namespace, resolver=resolve, resource_uid=uid)

            self._run(lookup, found, on_error=lambda message: QMessageBox.information(
                self, "CronJob logs", f"Could not find pods for CronJob {namespace}/{name}. "
                f"Check permission to list Jobs and Pods in this namespace.\n\n{message}"))
            return None
        if kind == "Pod":
            rows = list(what)
            spaces = {r.namespace for r in rows}
            if len(spaces) != 1:
                QMessageBox.information(self, "Logs of several pods", "Pick pods from one namespace (choose a namespace in the "
                                        "toolbar, or select fewer pods).")
                return None
            pods = [(r.name, [c[0] for c in pod_containers(r.raw) if c[1] == "Container"]) for r in rows]
            return self.open_multi_logs(f"{len(rows)} pods", rows[0].namespace, fixed=pods)
        text = selector_text((what.raw.get("spec") or {}).get("selector"))
        if not text:
            QMessageBox.information(self, "Logs of all pods", f"{kind} {what.name} has no label selector, so its pods cannot be "
                                    "found this way. Open the logs of one pod, or use View > Logs by label selector….")
            return None
        return self.open_multi_logs(f"{kind} {what.name}", what.namespace, selector=text)

    def logs_by_selector(self):
        """View > Logs by label selector…: ask for a selector and follow every matching pod of the namespace in front."""
        namespace = DEFAULT_NS if self.namespace() == ALL_NS else self.namespace()
        text, ok = QInputDialog.getText(self, "Logs by label selector", f"Label selector in namespace {namespace}\n"
                                        "(for example app=web,tier=frontend):")
        if not ok:
            return None
        problem = valid_selector(text)
        if problem:
            QMessageBox.information(self, "Logs by label selector", problem)
            return None
        return self.open_multi_logs(text.strip(), namespace, selector=text.strip())

    def open_multi_logs(self, title, namespace, selector="", fixed=None, resolver=None, resource_uid=""):
        key = ("multi", namespace, title, resource_uid) if resource_uid else ("multi", namespace, title)
        for i in range(self.log_tabs.count()):
            if getattr(self.log_tabs.widget(i), "key", None) == key:
                self.log_tabs.setCurrentIndex(i)
                self._show_log_dock()
                return self.log_tabs.widget(i)
        owned = resolver is not None
        if resolver is None:
            if fixed is not None:
                resolver = lambda _text, pods=fixed: pods
            else:
                resolver = lambda text, ns=namespace: [(n, c) for n, c, _phase in self.service.pods_by_selector(ns, text)]
        view = MultiLogView(self.service, namespace, resolver, self._run, selector=selector, fixed=fixed is not None or owned)
        view.key = key
        self.log_tabs.setCurrentIndex(self.log_tabs.addTab(view, f"Logs: {title}"))
        self._show_log_dock()
        return view

    def running_work(self):
        """What closing this cluster would stop (#502): (port forwards running, log streams running, tool windows open)."""
        forwards = self.port_forwards.active()
        streams = 0
        for index in range(self.log_tabs.count()):
            view = self.log_tabs.widget(index)
            if isinstance(view, PortForwardPanel):
                continue
            streams += len(getattr(view, "streams", None) or {}) if hasattr(view, "streams") else (
                1 if getattr(view, "_streamer", None) is not None else 0)
        windows = [w for w in self.findChildren(QWidget) if w.isWindow() and w is not self and w.isVisible()]
        return forwards, streams, windows

    def _close_log_tab(self, index):
        view = self.log_tabs.widget(index)
        if isinstance(view, PortForwardPanel):
            active = self.port_forwards.active()
            if active and QMessageBox.question(
                    self, "Stop port forwards", f"Cluster: {self.cluster_label()}\n{len(active)} port forward(s) are running. "
                    "Closing the Port forwards tab stops every forward. Continue?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        self.log_tabs.removeTab(index)
        view.stop()
        view.deleteLater()
        if self.log_tabs.count() == 0:
            self.log_dock.hide()

    def shutdown(self):
        """Stop every log stream; the shell calls this before discarding the workspace."""
        self._closed = True
        self._pool_tuner.stop()
        for timer in self._reload_timers.values():
            timer.stop()
        self.port_forwards.stop_all()  # no kubectl port-forward may outlive the window
        if getattr(self, "_search_dialog", None) is not None:
            self._search_dialog.close()  # stops a search still reading pages
        if getattr(self, "_capacity_dialog", None) is not None:
            self._capacity_dialog.close()
        for dialog in list(getattr(self, "_metrics_dialogs", [])):
            dialog.close()  # stops its sampling
        if getattr(self, "_trivy_dialog", None) is not None:
            self._trivy_dialog.close()
        if getattr(self, "_security_dialog", None) is not None:
            self._security_dialog.close()
        if getattr(self, "_preflight_dialog", None) is not None:
            self._preflight_dialog.close()
        if getattr(self, "_unused_dialog", None) is not None:
            self._unused_dialog.close()
        if getattr(self, "_health_dialog", None) is not None:
            self._health_dialog.close()
        if getattr(self, "_rightsizing_dialog", None) is not None:
            self._rightsizing_dialog.close()
        if getattr(self, "_rbac_dialog", None) is not None:
            self._rbac_dialog.close()
        for dialog in list(getattr(self, "_diagnostics_dialogs", [])):
            dialog.close()  # cancels an export that is still running; every window, not only the last one opened (#499)
            if dialog.job is not None and dialog.job.isRunning():
                dialog.job.wait(5000)  # closing the window does not wait; closing the cluster does, briefly, so no export outlives it
        if getattr(self, "_permissions_window", None) is not None:
            self._permissions_window.close()
        self.file_copies.cancel_all()  # nor a kubectl cp
        for host in list(self._terminal_hosts):
            host.close()  # ends its session, so no kubectl outlives the cluster
        self._auto_timer.stop()
        self._node_pods_timer.stop()
        self._stop_watchers()
        self._pending_loads.clear()
        for i in range(self.log_tabs.count()):
            self.log_tabs.widget(i).stop()

    # ---- worker plumbing ----------------------------------------------
    def _run(self, fn, on_result, *args, on_error=None):
        w = Worker(fn, *args)
        w.setAutoDelete(False)  # keep w.signals alive until its queued signal is delivered
        self._workers.add(w)
        w.context = self.context
        w.submitted = asked = time.perf_counter()

        def done(cb, *a):
            if not isValid(self):
                return
            self._workers.discard(w)
            if not self._closed:  # disconnected while this call was in flight: drop the result
                if timings.enabled:
                    began = time.perf_counter()
                    cb(*a)
                    end = time.perf_counter()
                    delivery = round(began - w.finished_at, 3) if w.finished_at is not None else None
                    timings.record("total", name_of(fn), end - asked, gui=round(end - began, 3),
                                   cluster=self.context, job_id=w.job_id, delivery=delivery)
                    return
                cb(*a)

        w.signals.result.connect(lambda r: done(on_result, r))
        w.signals.error.connect(lambda m: done(on_error or self._on_error, m))
        self.pool.start(w)

    def _tune_pool(self):
        """Adapt this cluster's pool to sustained pressure without unbounded thread growth."""
        if self._closed:
            return
        active = self.pool.activeThreadCount()
        queued = max(0, len(self._workers) - active)
        limit = self.pool.maxThreadCount()
        if queued >= CLUSTER_WORKER_QUEUE_HIGH and active >= limit and limit < CLUSTER_WORKER_MAX_THREADS:
            self._pool_scale_up_ticks += 1
            self._pool_idle_ticks = 0
            if self._pool_scale_up_ticks >= CLUSTER_WORKER_SCALE_UP_TICKS:
                self.pool.setMaxThreadCount(limit + 1)
                self._pool_scale_up_ticks = 0
        elif queued == 0 and active < limit and limit > CLUSTER_WORKER_THREADS:
            self._pool_idle_ticks += 1
            self._pool_scale_up_ticks = 0
            if self._pool_idle_ticks >= CLUSTER_WORKER_SCALE_DOWN_TICKS:
                self.pool.setMaxThreadCount(limit - 1)
                self._pool_idle_ticks = 0
        else:
            self._pool_scale_up_ticks = 0
            self._pool_idle_ticks = 0

    def port_forward_dialog(self, kind, row):
        return PortForwardDialog(kind, row.name, row.namespace, forward_ports(kind, row.raw), self)

    def start_port_forward(self, kind, row):
        """Right-click > Port forward… on a pod or service: ask for the ports, start `kubectl port-forward` and show the list.
        It changes nothing in the cluster, so a read-only cluster allows it."""
        dialog = self.port_forward_dialog(kind, row)
        accepted = dialog.exec() == QDialog.Accepted
        local, remote = getattr(dialog, "result_ports", (0, 0))
        remembered = getattr(getattr(dialog, "remember", None), "isChecked", lambda: False)()
        dialog.deleteLater()
        if not accepted:
            return None
        forward = self.port_forwards.start(self.context, row.namespace, kind, row.name, remote, local, kubeconfig=self.kubeconfig)
        self.message.emit(f"{self.cluster_label()}: forwarding {forward.target} port {remote}…")
        if getattr(dialog, "remember", None) is not None and remembered:
            try:
                SavedForwards(self.label_settings.store).add(SavedForwards.make(self.context, kind, row.namespace, row.name, remote, local))
            except OSError as e:
                self.message.emit(str(e))
        self.show_port_forwards()
        return forward

    def start_saved_forward(self, entry):
        """A forward kept earlier (Port forwards tab > Saved forwards): started again with the same ports."""
        forward = self.port_forwards.start(self.context, entry["ns"], entry["kind"], entry["name"], entry["remote"], entry["local"],
                                           kubeconfig=self.kubeconfig)
        self.message.emit(f"{self.cluster_label()}: forwarding {forward.target} port {entry['remote']}…")
        return forward

    def show_port_forwards(self):
        """Bring the Port forwards tab of the Logs & activity dock to the front, creating it on first use."""
        for i in range(self.log_tabs.count()):
            if getattr(self.log_tabs.widget(i), "key", None) == PortForwardPanel.key:
                self.log_tabs.setCurrentIndex(i)
                break
        else:
            panel = PortForwardPanel(self.port_forwards, saved=SavedForwards(self.label_settings.store), context=self.context,
                                     start=self.start_saved_forward)
            self.log_tabs.setCurrentIndex(self.log_tabs.addTab(panel, "Port forwards"))
            self.log_tabs.setTabToolTip(self.log_tabs.count() - 1, "Closing this tab stops every forward")
        self._show_log_dock()

    def remote_lister(self, namespace, pod):
        """fn(container, path, on_ok, on_error) for the file browser: `kubectl exec ... ls` on a worker. Looking only."""
        base = kubectl_base(self.context, self.kubeconfig)
        return lambda container, path, ok, bad: self._run(
            remote_files.list_directory, lambda result: ok(*result), base, namespace, pod, container, path,
            subprocess.run, self.process_variables(), on_error=lambda message: bad(message.split(": ", 1)[-1]))

    def browse_files(self, row, container=None, path="/"):
        """Right-click > Browse files… on a pod: look through the files of a container. Download… hands the chosen path to
        Copy files…."""
        names = self._container_names(row)
        dialog = FileBrowserDialog(f"Files: {row.namespace}/{row.name}", names, path, self.remote_lister(row.namespace, row.name),
                                   container=container, parent=self)
        wanted = []
        dialog.download_requested.connect(lambda c, p: (wanted.append((c, p)), dialog.accept()))
        dialog.exec()
        dialog.deleteLater()
        if wanted:
            return self.copy_files(row, container=wanted[0][0], remote=wanted[0][1])
        return None

    def browse_claim(self, row):
        """Right-click > Browse files… on a PersistentVolumeClaim: through a running pod that already mounts it. Nothing is
        started in the cluster, so a claim no pod uses says so."""
        self.message.emit(f"{self.cluster_label()}: looking for a pod that uses {row.name}…")
        self._run(lambda: [p.raw for p in self.service.list_pods(row.namespace)], lambda pods: self._claim_found(row, pods))

    def _claim_found(self, row, pods):
        users = remote_files.claim_users(pods, row.name)
        if not users:
            QMessageBox.information(self, "Browse files", f"No running pod in {row.namespace} uses the claim {row.name}, so there is "
                                    "nothing to browse it through. Klotse does not start a pod for this. Mount the claim in a pod "
                                    "first (a debug or utility pod will do).")
            return
        labels = [f"{pod} / {container}  (mounted at {mount})" for pod, container, mount in users]
        choice = labels[0]
        if len(users) > 1:
            choice, ok = QInputDialog.getItem(self, "Browse files", "Browse the claim through:", labels, 0, False)
            if not ok:
                return
        pod, container, mount = users[labels.index(choice)]
        dialog = FileBrowserDialog(f"Files of claim {row.namespace}/{row.name} (via {pod})", [container], mount,
                                   self.remote_lister(row.namespace, pod), parent=self)
        dialog.download_button.setEnabled(False)
        dialog.download_button.setToolTip(f"Use Copy files… on pod {pod} to download")
        dialog.exec()
        dialog.deleteLater()

    @staticmethod
    def _container_names(row):
        rows = pod_containers(row.raw)
        return [c[0] for c in rows if c[1] == "Container"] or [c[0] for c in rows]

    def _choose_remote(self, row, container, typed):
        """The Browse… button of Copy files…: a browser that returns a path. It starts in the folder of what was typed."""
        start = "/"
        if typed.startswith("/"):
            start = typed if typed.endswith("/") else remote_files.parent(typed)
        dialog = FileBrowserDialog(f"Choose a path: {row.namespace}/{row.name}", self._container_names(row), start,
                                   self.remote_lister(row.namespace, row.name), choose=True, container=container, parent=self)
        picked = dialog.chosen if dialog.exec() == QDialog.Accepted else None
        dialog.deleteLater()
        return picked

    def file_copy_dialog(self, row, container=None, remote=""):
        return FileCopyDialog(row.name, row.namespace, self._container_names(row), self, container=container, remote=remote,
                              browse=lambda c, typed: self._choose_remote(row, c, typed))

    def copy_files(self, row, container=None, remote=""):
        """Right-click > Copy files… on a pod: ask direction, container and paths, then run `kubectl cp` and show the list. A
        download changes nothing in the cluster, so read-only mode allows it; an upload writes into a container, so it does not."""
        dialog = self.file_copy_dialog(row, container, remote) if (container or remote) else self.file_copy_dialog(row)
        accepted = dialog.exec() == QDialog.Accepted
        values = getattr(dialog, "result_values", None)
        dialog.deleteLater()
        if not accepted or values is None:
            return None
        direction, container, local, remote = values
        if direction == UPLOAD:
            if not self._writable("copy files into a container"):
                return None
            ask = QMessageBox.question(self, "Upload to container", f"Cluster: {self.cluster_label()}\nCopy {local} to {row.name}:{remote}?\n\nAn existing file or "
                                       "folder there is replaced.", QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ask != QMessageBox.Yes:
                return None
        elif os.path.exists(local):
            ask = QMessageBox.question(self, "Replace local file", f"{local} already exists. Replace it?",
                                       QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ask != QMessageBox.Yes:
                return None
        try:
            copy = self.file_copies.start(self.context, row.namespace, row.name, container, direction, local, remote,
                                          kubeconfig=self.kubeconfig)
        except ValueError as e:
            QMessageBox.warning(self, "Copy files", str(e))
            return None
        if direction == UPLOAD:
            self.record_change("copy files to pod", f"{row.namespace}/{row.name} {remote}")
        self.message.emit(f"{self.cluster_label()}: copying {copy.description}…")
        self.show_file_copies()
        return copy

    def show_file_copies(self):
        """Bring the File copies tab of the Logs & activity dock to the front, creating it on first use."""
        for i in range(self.log_tabs.count()):
            if getattr(self.log_tabs.widget(i), "key", None) == FileCopyPanel.key:
                self.log_tabs.setCurrentIndex(i)
                break
        else:
            panel = FileCopyPanel(self.file_copies)
            self.log_tabs.setCurrentIndex(self.log_tabs.addTab(panel, "File copies"))
            self.log_tabs.setTabToolTip(self.log_tabs.count() - 1, "Closing this tab cancels running copies")
        self._show_log_dock()

    def show_apply_yaml(self):
        """File > Apply YAML…: paste or open manifests, check them with the server and apply them (server-side apply)."""
        dialog = self.apply_dialog()
        dialog.exec()
        dialog.deleteLater()

    def apply_dialog(self):
        ns = DEFAULT_NS if self.namespace() == ALL_NS else self.namespace()
        dialog = ApplyDialog(self.context, ns, self)
        dialog.set_read_only(self.read_only)

        def run(docs, dry_run):
            self.message.emit(f"{self.cluster_label()}: {'checking' if dry_run else 'applying'} {len(docs)} object(s)…")
            self._run(self.service.apply_documents, lambda results: dialog.show_results(results, dry_run), docs, ns, dry_run,
                      on_error=dialog.show_error)
        dialog.run_requested.connect(run)
        dialog.applied.connect(self.refresh)
        return dialog

    def permission_for(self, kind, action, row=None):
        """True / False / None (cannot tell) for whether the user may do `action` (k8s.permissions.ACTIONS) on a `kind` row.
        Only False is used, to add a note to a menu entry. The rules are those of one namespace, so a row from another
        namespace (the all-namespaces node-pods tab) is not judged, and with All namespaces selected nothing is."""
        found = self.permissions
        if found is None:
            return None
        namespace = getattr(row, "namespace", "") or ""
        if namespace and namespace != found.namespace:
            return None
        return found.allowed_action(kind, action)

    def _load_permissions(self):
        """Ask (quietly, in the background) what the user may do in the namespace in front, for the hints on menu entries.
        Any failure, a service that cannot say, or All namespaces simply means no hints."""
        namespace = self.namespace()
        fetch = getattr(self.service, "my_permissions", None)
        if fetch is None or namespace == ALL_NS:
            self.permissions = None
            return
        self._run(fetch, lambda data, ns=namespace: self._set_permissions(ns, data), namespace,
                  on_error=lambda _msg, ns=namespace: self._set_permissions(ns, None))

    def _set_permissions(self, namespace, data):
        if namespace == self.namespace():  # the answer for a namespace the user has left is dropped
            self.permissions = Permissions(data, namespace) if data else None

    def show_search(self):
        """View > Search objects…: one non-modal search window per workspace, brought to the front when asked for again."""
        dialog = getattr(self, "_search_dialog", None)
        if dialog is None:
            ns = "" if self.namespace() == ALL_NS else self.namespace()
            dialog = self._search_dialog = SearchDialog(self.context, ns, self)
            dialog.setWindowFlag(Qt.Window, True)
            dialog.search_requested.connect(self._run_search)
            dialog.goto_requested.connect(self.go_to_object)
        self._show_analysis(dialog, "Search objects")
        dialog.activateWindow()
        dialog.box.setFocus()
        return dialog

    def _run_search(self, text, namespace, cancel):
        dialog = self._search_dialog
        serial = dialog.serial
        find = getattr(self.service, "search_objects", None)
        if find is None:
            dialog.show_error(serial, "this service cannot search")
            return
        self._run(find, lambda answer: dialog.show_results(serial, *answer), text, namespace or None, cancel,
                  on_error=lambda msg: dialog.show_error(serial, msg))

    def record_change(self, action, target, result="started", detail=""):
        """Note in the local change log a change that is made outside the service (a kubectl or helm command). Never raises."""
        if self.audit_log is not None:
            self.audit_log.record(self.context, action, target, result, detail)

    def compare_objects(self, kind, rows):
        """Two selected rows of one list > Compare these two…: their YAML as a diff. Looking only (read-only mode allows it)."""
        dialog = CompareDialog(self.context, kind, rows[0], rows[1], self)
        dialog.setWindowTitle(aw.title(dialog.windowTitle(), self._alias()))
        dialog.exec()
        dialog.deleteLater()

    def _diagnostics_namespace(self):
        """Which namespace View > Export diagnostics… means, in this order: the one row selected in the Namespaces list when that
        list is in front (you do not have to *be in* the namespace), else the toolbar's namespace, else ask (a pick list of the
        cluster's namespaces). Returns ALL_NS when there is nothing to pick from (the caller explains), None when cancelled."""
        if self.foreground_key() == "namespaces":
            rows = self.ns_table.selected_rows()
            if len(rows) == 1:
                return rows[0].name
        current = self.namespace()
        if current != ALL_NS:
            return current
        names = [n for n in self._ns_names if n != ALL_NS]
        if not names:
            return ALL_NS
        name, ok = QInputDialog.getItem(self, "Export diagnostics", "Namespace to export (a bundle covers one namespace):", names, 0, False)
        return name if ok and name else None

    def export_diagnostics(self, namespace=None):
        """View > Export diagnostics… (for the namespace in front) or a Namespace's right-click entry: a zip of manifests, events, node
        conditions and pod logs. Looking only; Secrets are never read. Returns the dialog, or None when no namespace is chosen."""
        namespace = namespace or self._diagnostics_namespace()
        if namespace is None:
            return None
        if namespace == ALL_NS:
            QMessageBox.information(self, "Export diagnostics", "Choose one namespace in the toolbar first (or right-click a namespace "
                                    "in the Namespaces list): a bundle covers one namespace.")
            return None
        windows = [d for d in getattr(self, "_diagnostics_dialogs", []) if isValid(d) and (d.isVisible() or d.busy())]
        self._diagnostics_dialogs = windows
        for existing in windows:
            if existing.namespace == namespace and existing.isVisible():  # one window per namespace, brought to the front (#499)
                self._show_analysis(existing, "Export diagnostics")
                return existing
        from .. import __display_version__
        dialog = DiagnosticsDialog(self.service, self.context, namespace, __display_version__, self, label=self._cluster_label())
        self._diagnostics_dialogs.append(dialog)
        self._diagnostics_dialog = dialog
        self._show_analysis(dialog, "Export diagnostics")
        return dialog

    def show_rbac(self, subject=None):
        """View > RBAC lookup… (and a service account's Effective permissions…): who can do something, and what a subject can do,
        from the cluster's Roles and bindings, read on a worker. Looking only. Non-modal, one per workspace."""
        dialog = getattr(self, "_rbac_dialog", None)
        fresh = dialog is None
        if fresh:
            dialog = self._rbac_dialog = RbacDialog(self._cluster_label(), self)
            dialog.reload_button.clicked.connect(self._load_rbac)
        self._show_analysis(dialog, "RBAC lookup")
        if subject is not None:
            dialog.focus_subject(*subject)
        if fresh or dialog.rbac is None:
            self._load_rbac()
        return dialog

    def _load_rbac(self):
        dialog = self._rbac_dialog

        def done(data):
            dialog.show_data(data)
            if dialog.tabs.currentIndex() == 1 and dialog.subject_name.text().strip():
                dialog.run_permissions()  # a service account's menu opened it: answer as soon as the data is here
        self._analysis_load("rbac", dialog, self.service.rbac_data, done, scope="", loading=dialog.status)

    def show_rightsizing(self):
        """View > Right-sizing…: pods of the namespace in front (or all) with their usage are read on a worker (looking only) and
        compared with their requests and limits per workload. Non-modal, one per workspace, closed by shutdown."""
        dialog = getattr(self, "_rightsizing_dialog", None)
        if dialog is None:
            dialog = self._rightsizing_dialog = RightSizingDialog(self._cluster_label(), self._analysis_scope(), self)
            dialog.reload_button.clicked.connect(self._load_rightsizing)
            dialog.go_to_requested.connect(self.go_to_object)
        self._show_analysis(dialog, "Right-sizing")
        self._load_rightsizing()
        return dialog

    def _load_rightsizing(self):
        dialog = self._rightsizing_dialog
        namespace = None if self.namespace() == ALL_NS else self.namespace()
        pods = getattr(self.service, "list_pods_for_analysis", self.service.list_pods)  # big clusters: plain JSON, no model objects
        self._analysis_load("rightsizing", dialog, lambda: pods(namespace), lambda rows: dialog.show_pods(rows), scope=self._analysis_scope(),
                            loading=dialog.summary)

    def show_metrics_query(self, kind=None, row=None):
        """Right-click a Pod, Node, Deployment, StatefulSet or DaemonSet > Metrics query…: quick PromQL about it on the Prometheus /
        VictoriaMetrics source. View > Insights > Metrics query… (no kind or row) opens the same window for any query. The window opens even
        when no source is set: its Source… button picks one (the same dialog as Usage history and the cluster menu). A source set to a
        port-forward is reached through that forward (started here if needed). Looking only. Non-modal, one per object."""
        if getattr(self.service, "prometheus_query", None) is None:
            self.message.emit(f"{self.cluster_label()}: this service cannot run metric queries")
            return None
        if kind is None or row is None:
            kind, namespace, name = "Cluster", "", ""
            presets = []
            key = ("query", "cluster", self.context)
            title = aw.title("Metrics query", self._alias())
        else:
            namespace, name = getattr(row, "namespace", ""), row.name
            presets = prometheus.workload_queries(kind, namespace, name)
            key = ("query", kind, namespace, name)
            title = aw.title(f"Metrics: {kind} {namespace}/{name}", self._alias())
        windows = [d for d in getattr(self, "_metrics_dialogs", []) if d.isVisible()]
        self._metrics_dialogs = windows
        for existing in windows:
            if getattr(existing, "key", None) == key:
                existing.raise_()
                return existing
        holder = {"ref": None}  # the source the window queries; replaced when the source is changed or a forward restarts

        def run(promql, ok, bad):
            if holder["ref"] is None:
                bad("No Prometheus or VictoriaMetrics source is set. Use Source… to choose one.")
                return
            self._run(self.service.prometheus_query, ok, holder["ref"], promql, on_error=bad)

        def run_range(promql, seconds, ok, bad):
            if holder["ref"] is None:
                bad("No Prometheus or VictoriaMetrics source is set. Use Source… to choose one.")
                return
            self._run(self.service.prometheus_query_range, ok, holder["ref"], promql, seconds, on_error=bad)

        dialog = MetricsQueryDialog(title, "none set", presets, run, self, run_range=run_range)
        dialog.key = key
        dialog.setWindowFlag(Qt.Window, True)
        dialog.source_requested.connect(lambda: self._change_query_source(dialog, holder))
        dialog.show()
        dialog.raise_()
        self._metrics_dialogs.append(dialog)
        self._locate_query_source(dialog, holder)
        return dialog

    def _locate_query_source(self, dialog, holder):
        """Find the source the query window reads: the one set for this cluster (through its port-forward when it is one), else the first
        candidate that answers. The window shows what it found, or why nothing was found."""
        typed = self.metrics_sources.get(self.context)
        if typed == METRICS_SERVER:
            holder["ref"] = None
            try:
                dialog.set_source("metrics-server only", "Prometheus is not used for this cluster (Preferences > Metrics).")
            except RuntimeError:
                pass
            return

        def found(ref):
            holder["ref"] = ref
            try:
                dialog.set_source(prometheus.ref_text(ref) + (f" (port-forward on 127.0.0.1:{ref['local_port']})" if ref.get("local_port") else ""))
                dialog.raise_()  # starting a port-forward shows the Port forwards tab, which can take the focus: the window comes back
                dialog.activateWindow()
            except RuntimeError:  # the window was closed meanwhile
                pass
            self._load_metric_names(dialog, ref)

        def missing(reason):
            holder["ref"] = None
            try:
                dialog.set_source("none set", reason)
            except RuntimeError:
                pass

        if typed and self.metrics_sources.get_via(self.context) == "forward":
            try:
                ref = prometheus.parse_ref(typed)
            except ValueError as error:
                missing(str(error))
                return
            tls, insecure = self._forward_options()
            probe = {**ref, "scheme": "https" if tls else "", "insecure": insecure}

            def ready(forward):
                ready_ref = {**probe, "local_port": forward.local}
                self._run(self.service.prometheus_check, lambda _ok: found(ready_ref), ready_ref,
                          on_error=lambda message: missing(f"{prometheus.ref_text(ref)} through the port-forward: {message}"))

            self._ensure_source_forward(probe, ready, lambda reason: missing(f"{prometheus.ref_text(ref)}: {reason}"))
            return

        def find_source():
            """(ref, [what failed]) of the first source that answers the Prometheus API; runs on a worker."""
            notes = []
            candidates = [prometheus.with_auth(prometheus.parse_ref(typed), *self.metrics_sources.get_auth(self.context))] if typed else (self.service.find_prometheus() or [])[:3]
            for ref in candidates:
                try:
                    self.service.prometheus_check(ref)
                    return ref, notes
                except Exception as error:  # noqa: BLE001 - try the next candidate
                    notes.append(f"{prometheus.ref_text(ref)}: {error}")
            return None, notes

        def answered(answer):
            ref, notes = answer
            if ref is None:
                missing("none answered" + (f" ({'; '.join(notes[:2])})" if notes else " (none was found in the cluster)"))
            else:
                found(ref)

        self._run(find_source, answered, on_error=lambda message: missing(message))

    def _load_metric_names(self, dialog, ref):
        """Autocomplete: once per window, when Preferences > Metrics query asks for it, the source's metric names are fetched for the
        query box. Off by default, because a large source can have a very long list."""
        if not QueryDefaults(self.label_settings.store).autocomplete or getattr(self.service, "prometheus_metric_names", None) is None:
            return
        self._run(self.service.prometheus_metric_names, lambda names: dialog.set_metric_names(names), ref,
                  on_error=lambda message: self.message.emit(f"{self.cluster_label()}: metric names for autocomplete: {message}"))

    def _change_query_source(self, dialog, holder):
        """Source… in the query window: the same choice as Usage history's, saved for this cluster, then the window reads from it."""
        answer = self._ask_prometheus_source()
        if answer is None or not self._save_source(answer):
            return
        self._locate_query_source(dialog, holder)

    def show_metrics(self, kind, row):
        """Right-click a Pod, Node, Deployment, StatefulSet or DaemonSet > Usage history…: CPU and memory charts. With only metrics-server there
        is no history, so the window samples it every 15 s from the moment it opens (k8s/metrics_history.py). Looking only. Non-modal; one
        window per object (asking again brings it forward); all are closed with the cluster."""
        sample = getattr(self.service, "metrics_sample", None)
        if sample is None:
            self.message.emit(f"{self.cluster_label()}: this service cannot read metrics")
            return None
        selector = ""
        if kind in ("Deployment", "StatefulSet", "DaemonSet"):
            selector = selector_text((row.raw.get("spec") or {}).get("selector"))
            if not selector:
                QMessageBox.information(self, "Usage history", f"{kind} {row.name} has no label selector, so its pods cannot be found.")
                return None
        namespace = getattr(row, "namespace", "")  # a Node row has no namespace
        key = (kind, namespace, row.name)
        self._metrics_dialogs = [d for d in getattr(self, "_metrics_dialogs", []) if d.isVisible()]
        for existing in self._metrics_dialogs:
            if getattr(existing, "key", None) == key:
                existing.raise_()
                return existing
        available = getattr(self.service, "metrics_available", lambda: True)()
        what = f"{kind} {namespace + '/' if namespace else ''}{row.name}"
        dialog = MetricsDialog(aw.title(f"Usage history: {what}", self._alias()), lambda: sample(kind, namespace, row.name, selector),
                               metrics_history.reference_lines(kind, row), available, parent=self,
                               object_options={row.name: what, "total": what})
        dialog.key = key
        dialog.setWindowFlag(Qt.Window, True)
        def go_to_line(name):
            if name == row.name or kind in ("Pod", "Node"):
                target_kind, target_namespace, target_name = kind, namespace, row.name
            elif kind in ("Deployment", "StatefulSet", "DaemonSet"):
                target_kind, target_namespace, target_name = "Pod", namespace, name
            else:
                return
            self.go_to_object(target_kind, target_namespace, target_name)
        dialog.go_to_requested.connect(go_to_line)
        dialog.source_requested.connect(lambda: self._configure_prometheus(dialog, kind, row, selector))
        dialog.show()
        self._metrics_dialogs.append(dialog)
        self._offer_plugin_metrics(dialog, kind, row)
        self._offer_prometheus(dialog, kind, row, selector)
        return dialog

    def _offer_plugin_metrics(self, dialog, kind, row):
        """Add the metric sources of the enabled plugins for `kind` (API 13) to a Usage history window. Each read runs on the
        window's worker through plugins.host.read_metrics, which checks the plugin's answer before it reaches the chart."""
        if self.plugins is None:
            return
        info = resource_info(row)
        for plugin, source in self.plugins.metric_sources_for(kind):
            settings = self.plugins.settings_for(plugin.id, self.context)
            cache_dir = self.plugins.cache_dir(plugin.id)

            def fetch(seconds, plugin=plugin, source=source, settings=settings, cache_dir=cache_dir):
                series, warnings = read_metrics(plugin, source, kind, self.context, info, settings, seconds, cache_dir=cache_dir,
                                                api_client=lambda: self.service.api_client())
                return {key: {row.name: points} for key, points in series.items()}, warnings

            dialog.add_plugin_source(f"plugin:{plugin.id}:{source.key}", f"{source.title} · {plugin.name or plugin.id}",
                                     plugin.name or plugin.id, [(s.key, s.title, s.unit) for s in source.series], fetch)

    def show_metrics_many(self, kind, rows):
        """Right-click two or more rows > Usage history of N …: one chart with a line per object and a total, sampled from metrics-server
        while the window is open (the same as one object; a workload is read by its label selector). Up to `mh.MAX_OBJECTS` objects; the
        rest are left out and the status bar says so. Prometheus is not offered here (it is asked about one object at a time). Looking
        only. Non-modal; asking again for the same objects brings the window forward."""
        sample = getattr(self.service, "metrics_sample", None)
        if sample is None:
            self.message.emit(f"{self.cluster_label()}: this service cannot read metrics")
            return None
        picked = list(rows)
        if len(picked) > metrics_history.MAX_OBJECTS:
            self.message.emit(f"Usage history shows the first {metrics_history.MAX_OBJECTS} of the {counted(len(picked), kind)} selected")
            picked = picked[:metrics_history.MAX_OBJECTS]
        targets = []
        for row in picked:
            selector = ""
            if kind in ("Deployment", "StatefulSet", "DaemonSet"):
                selector = selector_text((row.raw.get("spec") or {}).get("selector"))
                if not selector:
                    QMessageBox.information(self, "Usage history", f"{kind} {row.name} has no label selector, so its pods cannot be found.")
                    return None
            targets.append((getattr(row, "namespace", ""), row.name, selector))  # a Node row has no namespace
        many_namespaces = len({ns for ns, _, _ in targets}) > 1
        key = ("many", kind, tuple(targets))
        self._metrics_dialogs = [d for d in getattr(self, "_metrics_dialogs", []) if d.isVisible()]
        for existing in self._metrics_dialogs:
            if getattr(existing, "key", None) == key:
                existing.raise_()
                return existing
        labels = [f"{ns}/{name}" if many_namespaces and ns else name for ns, name, _ in targets]

        def read():
            """One metrics-server reading per object, combined into the chart's lines."""
            return metrics_history.combine([(label, sample(kind, ns, name, sel)) for label, (ns, name, sel) in zip(labels, targets)])

        available = getattr(self.service, "metrics_available", lambda: True)()
        title = aw.title(f"Usage history: {counted(len(targets), kind)}", self._alias())
        object_options = {label: f"{kind} {label}" for label in labels}
        dialog = MetricsDialog(title, read, None, available, parent=self, allow_source=False,
                               object_options=object_options)
        dialog.key = key
        dialog.setWindowFlag(Qt.Window, True)
        def go_to_line(name):
            if name == "total":
                return
            for label, (namespace, object_name, _selector) in zip(labels, targets):
                if name == label:
                    self.go_to_object(kind, namespace, object_name)
                    return
        dialog.go_to_requested.connect(go_to_line)
        dialog.show()
        self._metrics_dialogs.append(dialog)
        return dialog

    def _prometheus_fetch(self, ref, kind, row, selector):
        namespace = getattr(row, "namespace", "")
        return lambda seconds: self.service.prometheus_history(ref, kind, namespace, row.name, selector, seconds)

    def _offer_prometheus(self, dialog, kind, row, selector, force=False, start_forward=True, forwarded=None):
        """Look for a Prometheus or VictoriaMetrics service in the background and, when one answers, add it to the window and switch to
        it. The service typed in Source… is used if there is one, else the Services of the cluster are searched (the best three candidates
        are tried through the API server proxy); the result is remembered for the next window. Nothing is shown if none is found."""
        find, check = getattr(self.service, "find_prometheus", None), getattr(self.service, "prometheus_check", None)
        if find is None or check is None:
            return
        manual = self.metrics_sources.get(self.context)
        if manual == METRICS_SERVER:
            dialog.set_source_note("Prometheus is not used for this cluster (Preferences > Metrics chooses metrics-server only).")
            return
        try:
            typed = forwarded or (prometheus.with_auth(prometheus.parse_ref(manual), *self.metrics_sources.get_auth(self.context))
                                  if manual else None)
        except ValueError as error:
            dialog.set_source_note(f"The saved Prometheus address is not valid: {error}")
            return
        if typed is not None and self.metrics_sources.get_via(self.context) == "forward" and not typed.get("local_port"):
            self._offer_forward(dialog, typed, kind, row, selector, start_forward)
            return
        if typed is None and isinstance(self._prometheus, dict):
            dialog.set_prometheus(prometheus.ref_text(self._prometheus), self._prometheus_fetch(self._prometheus, kind, row, selector))
            return
        if typed is None and self._prometheus is False and not force:
            return

        def work():
            """The first service that answers the Prometheus API: (ref, [what failed])."""
            notes = []
            for ref in ([typed] if typed else find()[:3]):
                try:
                    check(ref)
                    return ref, notes
                except Exception as error:  # noqa: BLE001 - try the next candidate
                    notes.append(f"{prometheus.ref_text(ref)}: {type(error).__name__}: {str(error).splitlines()[0][:120] if str(error) else ''}")
            return None, notes

        def done(answer):
            ref, notes = answer
            if ref is None:
                self._prometheus = False
                if typed or notes:  # something was tried: say why it was not used
                    try:
                        dialog.set_source_note("Prometheus / VictoriaMetrics was not used. " + "; ".join(notes[:2]))
                    except RuntimeError:
                        pass
                return
            self._prometheus = ref
            try:
                dialog.set_prometheus(prometheus.ref_text(ref), self._prometheus_fetch(ref, kind, row, selector))
            except RuntimeError:  # the window was closed while the service was being checked
                pass

        self._run(work, done, on_error=lambda _message: None)

    def find_metrics_sources(self, done):
        """Preferences > Metrics Add: the Prometheus / VictoriaMetrics services found on this cluster, as address texts, best first;
        done([]) when none is found. Runs in the background and saves nothing."""
        def work():
            return [prometheus.ref_text(ref) for ref in self.service.find_prometheus()]

        self._run(work, done, on_error=lambda _message: done([]))

    def check_metrics_source(self, text, done, auth=("", "", "")):
        """Preferences > Metrics Test: check `text` (a Prometheus / VictoriaMetrics address, or metrics-server) on this cluster in the
        background, then call done(message). Nothing is saved."""
        def work():
            if text == METRICS_SERVER:
                if self.service.metrics_available():
                    return "metrics-server answered: the metrics.k8s.io API is served here."
                raise RuntimeError("metrics-server is not installed on this cluster (metrics.k8s.io is not served).")
            ref = prometheus.with_auth(prometheus.parse_ref(text), *auth)
            self.service.prometheus_check(ref)
            return f"{prometheus.ref_text(ref)} answered the Prometheus API."

        self._run(work, done, on_error=done)

    def _forward_options(self, context=None):
        """(tls, insecure) for the port-forward of a cluster: its own choice, else the Preferences setting."""
        context = context or self.context
        tls_choice, insecure_choice = self.metrics_sources.get_tls(context), self.metrics_sources.get_insecure(context)
        return (self.forward_defaults.tls if tls_choice == "" else tls_choice == "on",
                self.forward_defaults.insecure if insecure_choice == "" else insecure_choice == "on")

    def _ask_prometheus_source(self):
        """The Source… dialog: (text, via, local, tls, insecure) to keep for this cluster, or None when cancelled (text "" = look for one
        automatically). Test checks the chosen settings; a forward it starts is stopped again when the dialog is cancelled."""
        sources, defaults = self.metrics_sources, self.forward_defaults
        own = sources.own(self.context) or {}  # the dialog edits this cluster's own entry, not the default it inherits
        dialog = PrometheusSourceDialog(own.get("ref", ""), own.get("via", "proxy"), own.get("local", 0),
                                        sources.get_tls(self.context), sources.get_insecure(self.context), defaults.tls, defaults.insecure, self)
        asked = []

        def candidates():
            if asked:
                return
            asked.append(True)

            def show(refs):
                try:
                    dialog.set_candidates(refs)
                except RuntimeError:  # the dialog was closed while the services were being listed
                    pass
            find = getattr(self.service, "find_prometheus", None)
            if find is None:
                show([])
            else:
                self._run(find, show, on_error=lambda _message: show([]))

        dialog.candidates_requested.connect(candidates)
        dialog.test_requested.connect(lambda: self._test_source(dialog))
        accepted = dialog.exec() == QDialog.Accepted
        answer = None
        if accepted:
            text, via, local = dialog.values()
            tls, insecure = dialog.options()
            answer = (text, via, local, tls, insecure)
            if via == FORWARD and dialog.remember.isChecked():
                self._remember_source_forward(text, local)
        dialog.deleteLater()
        if not accepted and self._source_forward is not None and not self._forward_users:
            self.port_forwards.stop(self._source_forward)  # started by Test, not used by any window
            self._source_forward = None
        return answer

    def _remember_source_forward(self, text, local):
        """Keep the port-forward of a chosen source in Saved forwards (Port forwards tab), with the local port it asked for."""
        try:
            ref = prometheus.parse_ref(text)
            SavedForwards(self.label_settings.store).add(SavedForwards.make(self.context, "Service", ref["namespace"], ref["name"], ref["port"], local))
        except (ValueError, OSError) as error:
            self.message.emit(f"{self.cluster_label()}: the forward was not kept in Saved forwards: {error}")

    def _test_source(self, dialog):
        """Test in Source…: check the typed service with the chosen settings, before anything is saved. Through a port-forward this starts
        (or reuses) the forward; the result is reported in the dialog, in the same words as a window's source problem."""
        def tell(ok, message):
            try:
                dialog.set_test_result(ok, message)
            except RuntimeError:  # the dialog was closed meanwhile
                pass
        try:
            text, via, local = dialog.values()
            tls_choice, insecure_choice = dialog.options()
        except ValueError as error:
            tell(False, str(error))
            return
        if not text:
            tell(False, "Name the service first; Test checks one service.")
            return
        try:
            ref = prometheus.parse_ref(text)
        except ValueError as error:
            tell(False, str(error))
            return
        name = prometheus.ref_text(ref)
        if via != FORWARD:
            self._run(self.service.prometheus_check, lambda _ok: tell(True, f"{name} answers the Prometheus API through the API server proxy."),
                      ref, on_error=lambda message: tell(False, f"{name} through the API server proxy: {message}"))
            return
        defaults = self.forward_defaults
        tls = defaults.tls if tls_choice == "" else tls_choice == "on"
        insecure = defaults.insecure if insecure_choice == "" else insecure_choice == "on"
        how = ("https" if tls else "plain HTTP") + (", certificate errors ignored" if insecure and tls else "")
        probe = {**ref, "scheme": "https" if tls else "", "insecure": insecure}

        def ready(forward):
            self._run(self.service.prometheus_check,
                      lambda _ok: tell(True, f"{name} answers through the port-forward on 127.0.0.1:{forward.local} ({how})."),
                      {**probe, "local_port": forward.local},
                      on_error=lambda message: tell(False, f"{name} through the port-forward on 127.0.0.1:{forward.local} ({how}): {message}"))

        self._ensure_source_forward(ref, ready, lambda reason: tell(False, f"{name}: {reason}"))

    def _ensure_source_forward(self, ref, on_ready, on_fail, start=True):
        """The port-forward to the service `ref` (namespace, name, port): the running one when it is the same service, else a new one (only
        when `start`). `on_ready(forward)` once it listens; `on_fail(reason)` with kubectl's words when it does not."""
        forward = self._source_forward
        same = forward is not None and forward.running and (forward.namespace, forward.name, forward.remote) == (ref["namespace"], ref["name"], ref["port"])
        if forward is not None and not same:
            self.port_forwards.stop(forward)  # another service was chosen, or the forward has stopped
            forward = self._source_forward = None
        if forward is None:
            if not start:
                on_fail("the port-forward is not running yet; it starts when a window or query needs it")
                return
            try:
                forward = self.port_forwards.start(self.context, ref["namespace"], "Service", ref["name"], ref["port"],
                                                   self.metrics_sources.get_local(self.context), kubeconfig=self.kubeconfig, origin="Usage history",
                                                   scheme="https" if ref.get("scheme") == "https" else "http")
            except ValueError as error:
                on_fail(f"port-forward not started: {error}")
                return
            self._source_forward = forward
            self.show_port_forwards()

        def settle():
            if getattr(self, "_closed", False) or forward.state == "starting":
                return
            self.port_forwards.changed.disconnect(settle)
            if forward.state == "active" and forward.local:
                on_ready(forward)
            else:
                on_fail("port-forward not started: " + explain_failure(forward.message))

        self.port_forwards.changed.connect(settle)
        if forward.state != "starting":
            settle()

    def configure_metrics_source(self):
        """Cluster list > Metrics source…: the same source choice as a usage window's Source…, saved for this cluster. Nothing is started
        unless the choice is a port-forward, and a window that is open keeps its own data until it is reopened."""
        answer = self._ask_prometheus_source()
        if answer is not None:
            self._save_source(answer)

    def _save_source(self, answer):
        """Keep a Source… answer (text, via, local, tls, insecure) for this cluster. False when it was refused or could not be saved."""
        text, via, local, tls, insecure = answer
        if text:
            try:
                prometheus.parse_ref(text)
            except ValueError as error:
                QMessageBox.warning(self, "Prometheus or VictoriaMetrics", str(error))
                return False
        try:
            own = self.metrics_sources.own(self.context) or {}  # the Source… dialog keeps the URL authentication already saved
            self.metrics_sources.set(self.context, text, via, local, tls, insecure, own.get("auth", ""), own.get("auth_env", ""),
                                     own.get("auth_user", ""))
        except OSError as error:
            QMessageBox.warning(self, "Cannot save", str(error))
            return False
        self._prometheus = None
        if via != "forward" and self._source_forward is not None:
            self.port_forwards.stop(self._source_forward)  # the forward is no longer the chosen source
            self._source_forward = None
        return True

    def _configure_prometheus(self, dialog, kind, row, selector):
        """Source… in a usage window: ask where to read from, check it, remember it for this cluster. OK connects: a port-forward is started
        here (or the one Test started is kept). Cancel closes a forward that only Test started."""
        answer = self._ask_prometheus_source()
        if answer is None or not self._save_source(answer):
            return
        dialog.clear_prometheus()
        self._offer_prometheus(dialog, kind, row, selector, force=True, start_forward=True)

    def _offer_forward(self, dialog, ref, kind, row, selector, start):
        """The service is read through a port-forward, with the SSL and certificate options of this cluster. When it cannot be reached the
        window says so in the same way as other source problems, and keeps showing metrics-server."""
        tls, insecure = self._forward_options()
        ref = {**ref, "scheme": "https" if tls else "", "insecure": insecure}
        if dialog not in self._forward_users:
            self._forward_users.add(dialog)
            dialog.finished.connect(lambda *_: self._release_forward(dialog))
        name = prometheus.ref_text(ref)

        def ready(forward):
            try:
                self._offer_prometheus(dialog, kind, row, selector, force=True, forwarded={**ref, "local_port": forward.local})
            except RuntimeError:  # the window was closed meanwhile
                pass

        def fail(reason):
            message = f"Prometheus {name} through a port-forward: {reason}. Showing metrics-server instead."
            try:
                dialog.set_source_note(message)
            except RuntimeError:
                return
            self.message.emit(f"{self.cluster_label()}: {message}")

        self._ensure_source_forward(ref, ready, fail, start=start)

    def _release_forward(self, dialog):
        """A usage window closed: the forward it read through stops when no other window still uses it."""
        self._forward_users.discard(dialog)
        if not self._forward_users and self._source_forward is not None:
            self.port_forwards.stop(self._source_forward)
            self._source_forward = None

    def show_trivy(self):
        """View > Trivy reports…: the Trivy Operator's vulnerability, config audit, exposed secret and RBAC reports, read on a worker
        (the Table of each report kind; a whole report only when opened). Looking only. Non-modal, one per workspace."""
        dialog = getattr(self, "_trivy_dialog", None)
        if dialog is None:
            dialog = self._trivy_dialog = TrivyDialog(self._cluster_label(), self)
            dialog.load_requested.connect(self._load_trivy)
            dialog.open_requested.connect(self._open_trivy_report)
        self._show_analysis(dialog, "Trivy reports")
        dialog.load_current()
        return dialog

    def _load_trivy(self, key):
        dialog = self._trivy_dialog
        read = getattr(self.service, "trivy_reports", None)
        if read is None:
            dialog.show_error(key, "this service cannot read Trivy reports")
            return

        def done(rows):
            if rows is None:
                dialog.show_missing(key)
            else:
                dialog.show_rows(key, rows)

        self._analysis_load("trivy:" + key, dialog, lambda: read(key), done, failed=lambda message: dialog.show_error(key, message))

    def _open_trivy_report(self, key, row):
        """Double-click on a row: read that whole report and show its findings."""
        title = f"{trivy.KINDS[key][1]}: {row['workload_kind']}/{row['workload']} {row['container']}".strip()
        self.message.emit(f"{self.cluster_label()}: reading the report of {row['workload'] or row['report']}…")

        def show(report):
            headings, rows = trivy.details(key, report)
            dialog = ReportDialog(title, headings, rows, trivy.scanned(report), self)
            dialog.setAttribute(Qt.WA_DeleteOnClose)
            dialog.show()
            self._report_dialogs = [d for d in getattr(self, "_report_dialogs", []) if d.isVisible()] + [dialog]

        self._run(lambda: self.service.trivy_report(key, row["namespace"], row["report"]), show)

    def show_security(self):
        """View > Pod security…: workloads (grouped, with pod counts) that break the baseline or restricted Pod Security Standards, from
        the pod manifests of the namespace in front (or all), read on a worker. Looking only. Non-modal, one per workspace."""
        dialog = getattr(self, "_security_dialog", None)
        if dialog is None:
            dialog = self._security_dialog = SecurityDialog(self._cluster_label(), self._analysis_scope(), self)
            dialog.reload_button.clicked.connect(self._load_security)
            dialog.go_to_requested.connect(self.go_to_object)
        self._show_analysis(dialog, "Pod security")
        self._load_security()
        return dialog

    def _load_security(self):
        dialog = self._security_dialog
        namespace = None if self.namespace() == ALL_NS else self.namespace()
        read = getattr(self.service, "pod_security_data", None)
        if read is None:
            dialog.show_error("this service cannot check pod security")
            return

        def work():
            data, problems = read(namespace)
            return pod_security.check(data), problems

        self._analysis_load("security", dialog, work, lambda answer: dialog.show_findings(*answer), scope=self._analysis_scope(),
                            loading=dialog.summary)

    def show_preflight(self):
        """View > Upgrade preflight…: deprecated APIs, PodDisruptionBudgets that allow no disruption, kubelet version skew and
        cert-manager certificate dates (k8s/preflight.py), read on a worker. Looking only. Non-modal, one per workspace."""
        dialog = getattr(self, "_preflight_dialog", None)
        if dialog is None:
            dialog = self._preflight_dialog = PreflightDialog(self._cluster_label(), "cluster-wide", self)
            dialog.reload_button.clicked.connect(self._load_preflight)
            dialog.go_to_requested.connect(self.go_to_object)
        self._show_analysis(dialog, "Upgrade preflight")
        self._load_preflight()
        return dialog

    def _load_preflight(self):
        dialog = self._preflight_dialog
        read = getattr(self.service, "preflight_data", None)
        if read is None:
            dialog.show_error("this service cannot do the preflight")
            return
        self._analysis_load("preflight", dialog, read, lambda answer: dialog.show_data(*answer), scope="cluster-wide",
                            loading=dialog.summary)

    def show_unused(self):
        """View > Unused objects…: ConfigMaps, Secrets and claims that nothing refers to, in the namespace in front (or all of them),
        judged from the manifests of pods, workloads, Ingresses and Service Accounts on a worker. Looking only (Secrets as
        metadata, never their data). Non-modal, one per workspace, closed by shutdown."""
        dialog = getattr(self, "_unused_dialog", None)
        if dialog is None:
            dialog = self._unused_dialog = UnusedDialog(self._cluster_label(), self._analysis_scope(), self)
            dialog.reload_button.clicked.connect(self._load_unused)
            dialog.go_to_requested.connect(self.go_to_object)
        self._show_analysis(dialog, "Unused objects")
        self._load_unused()
        return dialog

    def _load_unused(self):
        dialog = self._unused_dialog
        namespace = None if self.namespace() == ALL_NS else self.namespace()

        def read():
            data, problems, missing = self.service.unused_data(namespace)
            if missing:
                return None, missing, problems
            judged = {"ConfigMap": len(data.get("configmaps", [])), "Secret": len(data.get("secrets", [])),
                      "PersistentVolumeClaim": len(data.get("pvcs", []))}
            return (unused.find_unused(data), judged), [], problems

        def done(answer):
            result, missing, problems = answer
            if result is None:
                dialog.show_refused(missing, problems)
            else:
                dialog.show_result(result[0], result[1], problems)

        self._analysis_load("unused", dialog, read, done, scope=self._analysis_scope(), loading=dialog.summary)

    def show_health(self):
        """View > Health check…: manifests of the namespace in front (all namespaces too) are read on a worker and checked
        (k8s/health.py). Looking only. Non-modal, one per workspace, closed by shutdown."""
        dialog = getattr(self, "_health_dialog", None)
        if dialog is None:
            dialog = self._health_dialog = HealthDialog(self._cluster_label(), self._analysis_scope(), self)
            dialog.reload_button.clicked.connect(self._load_health)
            dialog.go_to_requested.connect(self.go_to_object)
        self._show_analysis(dialog, "Health check")
        self._load_health()
        return dialog

    # ---- what the analysis windows share (#499) --------------------------------------------------------------------
    def _analysis_scope(self):
        return "all namespaces" if self.namespace() == ALL_NS else f"namespace {self.namespace()}"

    def cluster_label(self):
        """The cluster as the user named it, with its context in brackets when they differ: for messages and confirmations."""
        alias = self._alias()
        return alias if alias == self.context else f"{alias} ({self.context})"

    def _alias(self):
        """The name the user gave this cluster (MainWindow sets `display_name`), else its kubeconfig context."""
        return getattr(self, "display_name", "") or self.context

    def _cluster_label(self):
        """The alias, with the kubeconfig context in brackets when they differ, for an analysis window's heading."""
        name = self._alias()
        return name if name == self.context else f"{name} ({self.context})"

    def _show_analysis(self, dialog, name):
        """Title the window '{name} — {alias}' (two clusters' windows differ in the taskbar) and bring it to the front."""
        dialog.setWindowTitle(aw.title(name, self._alias()))
        dialog.show()
        dialog.raise_()

    def _bump_analysis(self, key):
        """A new load of an analysis window: returns its serial. An answer for an older serial is dropped, so a slow answer
        cannot replace a newer one (#499)."""
        serials = self.__dict__.setdefault("_analysis_serials", {})
        serials[key] = serials.get(key, 0) + 1
        return serials[key]

    def _analysis_current(self, key, serial):
        return self.__dict__.get("_analysis_serials", {}).get(key) == serial

    def _analysis_load(self, key, dialog, read, done, failed=None, scope=None, loading=None):
        """Run one load of an analysis window: Refresh is disabled until the answer of this load arrives, an older load's answer is
        dropped, and with `scope` the heading is rewritten to the scope this load reads (it used to keep the scope of the opening)."""
        button = dialog.reload_button
        if scope is not None:
            dialog.header.setText(aw.heading(self._cluster_label(), scope))
        if loading is not None:
            loading.setText(aw.LOADING)
        button.setEnabled(False)
        serial = self._bump_analysis(key)
        pending = getattr(dialog, "_analysis_pending", None)  # keys still loading in this window (Trivy: one per tab)
        if pending is None:
            pending = dialog._analysis_pending = set()
        pending.add(key)

        def arrived():
            pending.discard(key)
            button.setEnabled(not pending)  # Refresh stays off while any load of this window is on the way

        def ok(result):
            if self._analysis_current(key, serial):
                arrived()
                done(result)

        def bad(message):
            if self._analysis_current(key, serial):
                arrived()
                (failed or dialog.show_error)(message)
        self._run(read, ok, on_error=bad)

    def _load_health(self):
        dialog = self._health_dialog
        namespace = None if self.namespace() == ALL_NS else self.namespace()

        def read():
            data, problems = self.service.health_data(namespace)
            return health.check(data), problems
        self._analysis_load("health", dialog, read, lambda result: dialog.show_findings(*result), scope=self._analysis_scope(),
                            loading=dialog.summary)

    def show_capacity(self):
        """View > Capacity…: nodes and every pod are read on a worker (looking only) and shown per node and per namespace. The
        window is non-modal and reloads from its own button; one per workspace."""
        dialog = getattr(self, "_capacity_dialog", None)
        if dialog is None:
            dialog = self._capacity_dialog = CapacityDialog(self._cluster_label(), self)
            dialog.reload_button.clicked.connect(self._load_capacity)
        self._show_analysis(dialog, "Capacity")
        self._load_capacity()
        return dialog

    def _load_capacity(self):
        dialog = self._capacity_dialog

        def read():
            both = getattr(self.service, "capacity_data", None)
            return both() if both is not None else (self.service.list_nodes(), self.service.list_pods(None))
        self._analysis_load("capacity", dialog, read, lambda data: dialog.show_data(*data), scope="", loading=dialog.summary)

    def show_permissions(self):
        """View > My permissions…: the user's own permissions in the namespace in front, and a Can I? check. Non-modal, one per
        workspace (#499: it was modal and opened after a background read, interrupting whatever came next)."""
        scope = getattr(self.tabs.currentWidget(), "fixed_namespace", self.namespace())
        ns = DEFAULT_NS if scope == ALL_NS else scope
        self.message.emit(f"{self.cluster_label()}: reading your permissions in {ns}…")
        self._run(self.service.my_permissions, lambda perms: self._permissions_ready(ns, perms), ns)

    def permissions_dialog(self, ns, perms):
        dialog = PermissionsDialog(self._cluster_label(), ns, perms, self)

        def check(verb, group, resource, name):  # the window may have been replaced (and deleted) before the answer comes
            self._run(self.service.can_i, lambda answer: isValid(dialog) and dialog.show_check(*answer), verb, group, resource, ns, name,
                      on_error=lambda msg: isValid(dialog) and dialog.show_check(error=msg))
        dialog.check_requested.connect(check)
        return dialog

    def _permissions_ready(self, ns, perms):
        if self._closed:
            return None
        old = getattr(self, "_permissions_window", None)
        if old is not None:
            old.close()
            old.deleteLater()
        dialog = self._permissions_window = self.permissions_dialog(ns, perms)
        dialog.setWindowFlag(Qt.Window, True)
        self._show_analysis(dialog, "My permissions")
        return dialog

    def _load_events(self, row):
        """The Details panel's Events view asked for the events of `row`; the answer (or the reason there is none) goes
        into the panel, not into a dialog: a missing permission to read events is not worth interrupting for."""
        meta = row.raw.get("metadata") or {}
        self._run(self.service.list_object_events, lambda events, r=row: self.detail.show_events(r, events),
                  meta.get("namespace") or "", meta.get("uid"), on_error=lambda msg, r=row: self.detail.show_events(r, error=msg))

    def refresh_theme(self):
        """A theme change: the read-only banner takes the new warning colours (#501: it kept the old ones until a restart)."""
        self.read_only_label.setStyleSheet(theme.warning_style())

    def set_read_only(self, on):
        """Read-only mode: the banner shows and every change this window could make is refused with an explanation. The
        service refuses as well (KubeService.read_only), so nothing slips past the buttons."""
        self.read_only = on = bool(on)
        try:
            self.service.read_only = on
        except AttributeError:
            pass
        self.read_only_label.setStyleSheet(theme.warning_style())
        self._read_only_action.setVisible(on)
        self.read_only_changed.emit(on)

    def _writable(self, what):
        """True unless the cluster is read-only; then it says so (once per attempt) and returns False."""
        if not self.read_only:
            return True
        QMessageBox.information(self, "Read-only cluster", f"{self.context} is in read-only mode, so you cannot {what}.\n\n"
                                "View > Read-only mode turns it off.")
        return False

    def _load_related(self, row):
        """The Details panel's Related view asked for the objects around `row`; the answer (or why there is none) goes into the
        panel. Only manifests of other objects are read, never a Secret's data."""
        find = getattr(self.service, "related_objects", None)
        if find is None:
            self.detail.show_related(row, [])
            return
        self._run(find, lambda relations, r=row: self.detail.show_related(r, relations), getattr(row, "table_kind", ""), row.raw,
                  on_error=lambda msg, r=row: self.detail.show_related(r, error=msg))

    LIST_VIEWS = {"Pod": "pods", "Deployment": "deployments", "ReplicaSet": "replicasets", "StatefulSet": "statefulsets"}

    def open_workload_navigation(self, target, children):
        """Browse one ownership step in a list pinned to the source namespace."""
        if self._closed:
            return
        direction = "children" if children else "owner"
        key = f"workload-navigation:{direction}:{target.kind}:{target.namespace}:{target.name}:{target.uid}"
        if key not in self.views:
            kind = workload_navigation.CHILD_KIND[target.kind] if children else target.kind
            template_key = self.LIST_VIEWS.get(kind) or SPEC_BY_KIND[kind].key
            table = ResourceTable(self.views[template_key][0].core_columns, kind, customizable=False)
            source = f"{target.kind} {target.namespace}/{target.name}"
            title = f"{plural_label(kind)} owned by {source}" if children else source
            table.view_key = key
            table.fixed_namespace = target.namespace
            table.set_page_title(title)
            table.page_subtitle.hide()
            table.filter.setPlaceholderText(f"Filter {plural_label(kind)} in {target.namespace}…")
            table.refresh_requested.connect(lambda: self.load_view(key))
            table.permissions_requested.connect(self.show_permissions)
            table.permission_check = self.permission_for
            table.selected.connect(lambda row: self._show_detail_row(table, row) if self.foreground_key() == key else None)
            self._hook_table(table)
            self._wire_workload_navigation(table)
            self._wire_table_actions(table)

            def fetch(_):
                if children:
                    return self.service.list_workload_children(target)
                return self.service.read_workload_owner(target)

            def loaded(rows):
                table.set_rows(rows)
                if not children:
                    table.select_when_loaded(target.name, target.namespace)
                if self.foreground_key() == key:
                    self._sync_details_to_tab(table)

            self.views[key] = (table, title)
            self.loaders[key] = (fetch, False, loaded)
        if not children:
            self.views[key][0].filter.clear()
        self.open_view(key, reload=True)

    def go_to_object(self, kind, namespace, name):
        """A link in the Related view: take the user to that object. A node opens its own tab and a namespace its pods (as Go to
        does); any other kind opens its list, scoped to the object's namespace unless All namespaces is chosen, with the object
        selected so Details shows it."""
        if kind == "Node":
            self.go_to("node", name)
            return
        if kind == "Namespace":
            self.go_to("namespace", name)
            return
        key = self.LIST_VIEWS.get(kind) or (SPEC_BY_KIND[kind].key if kind in SPEC_BY_KIND else None)
        if key is None:
            custom_keys = {"NodePool": "cr:nodepools.karpenter.sh", "NodeClaim": "cr:nodeclaims.karpenter.sh",
                           "EC2NodeClass": "cr:ec2nodeclasses.karpenter.k8s.aws"}
            key = custom_keys.get(kind)
        if key is None or key not in self.views:
            self.message.emit(f"{self.cluster_label()}: there is no list for {kind} to go to")
            return
        if namespace and self.namespace() not in (ALL_NS, namespace) and not self.set_namespace(namespace):
            self.message.emit(f"{self.cluster_label()}: namespace {namespace} is not in the list (refresh and try again)")
        self.open_view(key)
        self.views[key][0].select_when_loaded(name, namespace)

    def _on_error(self, msg):
        """A failed action: a readable sentence in a box titled by where it went wrong (the cluster, the network, a local check),
        and the complete text in Logs & activity > Activity, where it can be copied."""
        title, text = describe(msg)
        first = (text.splitlines() or [""])[0]
        self.message.emit(f"{self.cluster_label()}: {first}")
        self.activity.add(False, first, str(msg))
        more = "\n\nThe complete error is in View > Operations > Activity." if str(msg).strip() != text.strip() else ""
        QMessageBox.warning(self, title, f"{self.context}\n\n{text}{more}")

    def show_activity(self):
        """Bring the Activity tab of the Logs & activity dock to the front, creating it on first use."""
        for i in range(self.log_tabs.count()):
            if getattr(self.log_tabs.widget(i), "key", None) == ActivityPanel.key:
                self.log_tabs.setCurrentIndex(i)
                break
        else:
            self.log_tabs.setCurrentIndex(self.log_tabs.addTab(ActivityPanel(self.activity), "Activity"))
        self._show_log_dock()

    # ---- actions -------------------------------------------------------
    def api_loader(self):
        """The cluster's API resources for the role editor's pickers: one index per workspace, loaded once in the
        background and reused by every later edit (the editor's Reload button refreshes it)."""
        if getattr(self, "_api_loader", None) is None:
            self._api_loader = ApiIndexLoader(self.service, self._run, ApiIndex(), parent=self)
        self._api_loader.start()
        return self._api_loader

    def account_directory(self):
        """The cluster's service accounts for the binding editor's picker: loaded once, in the background."""
        if getattr(self, "_accounts", None) is None:
            self._accounts = AccountDirectory(self.service, self._run, parent=self)
        self._accounts.start()
        return self._accounts

    MAX_DOCK_SHARE = 0.5  # the Details dock may take at most this much of the window, so it never covers the lists

    def _limit_dock(self, *_args):
        """Cap the Details dock at half the window (width at the sides, height at the top or bottom); a floating one is free."""
        dock = self.detail_dock
        free = 16777215  # QWIDGETSIZE_MAX
        if dock.isFloating():
            dock.setMaximumSize(free, free)
            return
        area = self.dockWidgetArea(dock)
        if area in (Qt.LeftDockWidgetArea, Qt.RightDockWidgetArea):
            dock.setMaximumSize(max(100, int(self.width() * self.MAX_DOCK_SHARE)), free)
        else:
            dock.setMaximumSize(free, max(80, int(self.height() * self.MAX_DOCK_SHARE)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._limit_dock()

    def secret_directory(self, namespace):
        """The secret names of one namespace for the service account editor's pickers: loaded once per namespace."""
        directories = self.__dict__.setdefault("_secret_directories", {})
        if namespace not in directories:
            directories[namespace] = SecretDirectory(self.service, self._run, namespace, parent=self)
        directories[namespace].start()
        return directories[namespace]

    def ingress_class_directory(self):
        """The cluster's IngressClasses for the Ingress editor: loaded once, in the background."""
        if getattr(self, "_ingress_classes", None) is None:
            self._ingress_classes = IngressClassDirectory(self.service, self._run, parent=self)
        self._ingress_classes.start()
        return self._ingress_classes

    def configmap_directory(self, namespace):
        """The config map names of one namespace for the Environment table: loaded once per namespace."""
        directories = self.__dict__.setdefault("_configmap_directories", {})
        if namespace not in directories:
            directories[namespace] = ConfigMapDirectory(self.service, self._run, namespace, parent=self)
        directories[namespace].start()
        return directories[namespace]

    def service_directory(self, namespace):
        """The service names of one namespace for the Ingress editor: loaded once per namespace."""
        directories = self.__dict__.setdefault("_service_directories", {})
        if namespace not in directories:
            directories[namespace] = ServiceDirectory(self.service, self._run, namespace, parent=self)
        directories[namespace].start()
        return directories[namespace]

    def label_directory(self, namespace):
        """The labels on the pods of one namespace for the selector boxes: loaded once per namespace."""
        directories = self.__dict__.setdefault("_label_directories", {})
        if namespace not in directories:
            directories[namespace] = LabelDirectory(self.service, self._run, namespace, parent=self)
        directories[namespace].start()
        return directories[namespace]

    def _has_form(self, kind, raw):
        """Whether the kind has a form editor for this manifest (an aggregated role's rules are overwritten, so no)."""
        return (kind in RULE_KINDS and not raw.get("aggregationRule")) or kind in BINDING_KINDS \
            or kind == "ServiceAccount" or kind in EDIT_KINDS or kind in DATA_KINDS or kind in NETWORK_KINDS

    def _form_for(self, kind, raw, namespace, creating=False, secret_data=None):
        if kind in RULE_KINDS:
            return RoleEditDialog(kind, raw, self.api_loader(), self)
        if kind in BINDING_KINDS:
            return BindingEditDialog(kind, raw, self.account_directory(), self)
        if kind == "ServiceAccount":
            return ServiceAccountEditDialog(kind, raw, self.secret_directory(namespace), self)
        if kind in NETWORK_KINDS:
            return NetworkEditDialog(kind, raw, self, create=creating, namespaces=self._namespace_names(),
                                     classes=self.ingress_class_directory() if kind == "Ingress" else None,
                                     labels=self.label_directory((raw.get("metadata") or {}).get("namespace") or namespace)
                                     if kind != "Ingress" else None,
                                     services=self.service_directory((raw.get("metadata") or {}).get("namespace") or namespace)
                                     if kind == "Ingress" else None)
        if kind in DATA_KINDS:
            return DataEditDialog(kind, raw, self, secret_data=secret_data, create=creating,
                                  namespaces=self._namespace_names())
        ns = (raw.get("metadata") or {}).get("namespace") or namespace
        return WorkloadEditDialog(kind, raw, self, create=creating, namespaces=self._namespace_names(),
                                  ref_names={"Secret": self.secret_directory(ns), "ConfigMap": self.configmap_directory(ns)})

    def _namespace_names(self):
        return [self.ns_combo.itemText(i) for i in range(self.ns_combo.count()) if self.ns_combo.itemText(i) != ALL_NS]

    def edit_resource(self, kind, row):
        if kind == "Secret" and not getattr(row, "secret_loaded", True):
            # never edit from metadata alone: the data must be read first (or the edit would drop it)
            self._load_secret(row, lambda loaded: self.edit_resource(kind, loaded))
            return
        self._edit_flow(kind, row.raw, row.name, getattr(row, "namespace", ""),
                        secret_data=getattr(row, "secret_data", None))

    def create_resource(self, kind):
        """New Deployment, DaemonSet, StatefulSet, Pod, ConfigMap or Secret: the form (or YAML) starts from a skeleton in the
        chosen namespace."""
        namespace = DEFAULT_NS if self.namespace() == ALL_NS else self.namespace()
        if kind in self._custom_kinds:
            group, version, plural, namespaced = self._custom_kinds[kind]
            raw = gateway_api.skeleton(kind, namespace, version)
            self._edit_flow(kind, raw, "", "", creating=True)
            return
        raw = (new_manifest(kind, namespace) if kind in DATA_KINDS else
               network_manifest(kind, namespace) if kind in NETWORK_KINDS else skeleton(kind, namespace))
        self._edit_flow(kind, raw, "", "", creating=True)

    def copy_resource(self, kind, row):
        """Right-click > Copy as new…: the New form (or YAML) starts from this object, cleaned of what the cluster filled in and
        made safe to run beside the original (see k8s/clone.py). Nothing is created until Create is pressed."""
        if not self._writable("create objects"):
            return
        try:
            body, notes = clone_manifest(kind, row.raw)
        except ValueError as error:
            self._on_error(str(error))
            return
        self.message.emit(f"Copy of {kind} {row.name}: " + "; ".join(notes))
        self._edit_flow(kind, body, "", "", creating=True)

    def _edit_flow(self, kind, raw, name, namespace, creating=False, secret_data=None, pending=None):
        """The form and the YAML editor are two views of one manifest: each hands its current (pending) changes to the
        other, until one of them saves or the user cancels. `pending` reopens the editor with a save's refused text (#496);
        `raw` stays the object as it was read, so the review still shows the whole change."""
        if not self._writable("create or edit objects"):
            return
        current, from_yaml, stay_yaml = (pending if pending is not None else raw), False, False
        while True:
            form = None
            if self._has_form(kind, current) and not stay_yaml:
                try:
                    form = self._form_for(kind, current, namespace or (current.get("metadata") or {}).get("namespace", ""),
                                          creating, secret_data)
                except Exception as error:  # noqa: BLE001 - YAML typed by hand that the form cannot show
                    if not from_yaml:
                        raise
                    QMessageBox.warning(self, "Edit in form", f"The form cannot show this YAML ({error}). "
                                        "Fix it here, or keep editing as YAML.")
            stay_yaml = False
            if form is not None:
                accepted = form.exec() == QDialog.Accepted
                form.deleteLater()
                if accepted:
                    verdict = self._review(kind, name, form.result_body, raw, creating)
                    if verdict == SAVE:
                        self._submit(kind, name, form.result_body, creating, namespace, on_refused=self._reopener(
                            kind, raw, name, namespace, creating, secret_data))
                        return
                    if verdict == CANCEL:
                        return
                    current = form.result_body  # back to editing: the form again, with what was typed
                    continue
                if not form.wants_yaml:
                    return
                current = getattr(form, "pending", None) or current  # the form's pending changes, shown in YAML
            warnings = [] if creating else care_warnings(kind, current)
            note = "" if creating else "\n\n".join(
                ([aggregated_note(current)] if kind in RULE_KINDS and aggregated_note(current) else []) + warnings)
            title = f"New {kind}" if creating else f"Edit {kind} {name}"
            dlg = EditDialog(title, current, self, note=note, can_form=self._has_form(kind, current))
            self._attach_schema(dlg, kind, current)
            if dlg.exec() == EditDialog.Accepted:
                meta = (current or {}).get("metadata") or {}
                if not confirm_risky(self, kind, name, warnings, namespace=meta.get("namespace") or namespace,
                                     context=self.context):
                    return
                verdict = self._review(kind, name, dlg.result_body, raw, creating)
                if verdict == SAVE:
                    self._submit(kind, name, dlg.result_body, creating, on_refused=self._reopener(
                        kind, raw, name, namespace, creating, secret_data))
                    return
                if verdict == CANCEL:
                    return
                current, from_yaml, stay_yaml = dlg.result_body, True, True  # back to editing: the YAML again, as typed
                continue
            if not getattr(dlg, "wants_form", False):
                return
            current, from_yaml = dlg.pending_body, True  # the YAML as typed, shown in the form

    def _attach_schema(self, dialog, kind, manifest):
        """Give the YAML editor field help from this cluster's OpenAPI: the document for the kind's group and version is read on a worker (and kept
        for the next editor); until it arrives, and when the cluster has none, the editor says so and works as before."""
        if getattr(dialog, "help", None) is None:
            return
        path = schema_help.openapi_path(kind, str((manifest or {}).get("apiVersion", "")))
        load = getattr(self.service, "openapi_document", None)
        if path is None or load is None:
            dialog.help.set_unavailable("this kind's schema document is not known" if path is None else "this service cannot read OpenAPI")
            return
        api_version = str((manifest or {}).get("apiVersion", ""))
        if path in self._schemas:
            dialog.help.set_schema(self._schemas[path], kind, api_version)
            return
        dialog.help.set_loading()

        def done(document):
            self._schemas[path] = document
            try:
                dialog.help.set_schema(document, kind, api_version)
            except RuntimeError:  # the editor was closed while the document was loading
                pass

        def failed(message):
            try:
                dialog.help.set_unavailable((message.splitlines() or [""])[0][:120] or "the cluster did not answer")
            except RuntimeError:
                pass

        self._run(lambda: load(path), done, on_error=failed)

    def _review(self, kind, name, body, original, creating):
        """Before an edit is stored: ask the server for a dry run (it validates, applies defaults and admission, stores nothing) and
        show what would change in the object. Returns SAVE, EDIT (back to editing) or CANCEL. Skipped (SAVE) when reviewing is switched
        off, for Secrets (their values are never shown; they are saved as a patch of the keys changed) and when the service cannot dry-run."""
        dry_run = getattr(self.service, "dry_run_save", None)
        if not self.review_changes or kind == "Secret" or dry_run is None:
            return SAVE
        label = name or (body.get("metadata") or {}).get("name", "")
        dialog = ReviewDialog(f"{'New' if creating else 'Review'} {kind} {label}".strip(), self)
        custom = self._custom_kinds.get(kind)

        def show(result):
            lines, summary = ([], "")
            if result.get("ok"):
                lines, summary = diff_text(kind, label, original, result.get("stored") or body, creating)
            try:
                dialog.show_result(result, lines, summary)
            except RuntimeError:  # the window was closed and deleted while the server was answering
                pass

        self._run(lambda: dry_run(kind, body, creating, custom), show,
                  on_error=lambda message: show({"ok": False, "message": message}))
        dialog.exec()
        verdict = dialog.verdict
        dialog.deleteLater()
        return verdict

    def _reopener(self, kind, raw, name, namespace, creating, secret_data):
        """What to do with a save the server refused: offer to open the editor again with the same changes (#496)."""
        return lambda body: self._edit_flow(kind, raw, name, namespace, creating, secret_data, pending=body)

    def _submit(self, kind, name, body, creating, namespace="", on_refused=None):
        name = name or (body.get("metadata") or {}).get("name", "")

        def failed(message):
            # The editor has closed; the typed changes are not lost: the user may open it again with them (#496)
            self._on_error(message)
            if on_refused is not None and QMessageBox.question(
                    self, "Changes not saved", "Open the editor again with the changes you made?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes:
                on_refused(body)

        on_error = failed if on_refused is not None else self._on_error

        def run(fn, ok, *args):
            if on_refused is None:  # the usual call, as it always was
                self._run(fn, ok, *args)
            else:
                self._run(fn, ok, *args, on_error=on_error)
        if kind == "Secret" and not creating:  # the form hands over a patch with only what changed, never the whole Secret
            self.message.emit(f"Saving Secret {name}…")
            run(self.service.patch_secret, lambda _: self._saved(kind, name), namespace, name, body)
            return
        custom = self._custom_kinds.get(kind)
        if custom is not None:  # a Gateway API object: the dynamic custom-object calls
            group, version, plural, namespaced = custom
            ns = (body.get("metadata") or {}).get("namespace") or ""
            if creating:
                self.message.emit(f"Creating {kind} {name}…")
                run(self.service.create_custom, lambda _: self._created(kind, name), group, version, plural, namespaced, body)
            else:
                self.message.emit(f"Saving {kind} {name}…")
                run(self.service.replace_custom, lambda _: self._saved(kind, name), group, version, plural, namespaced, ns, name, body)
            return
        if creating:
            self.message.emit(f"Creating {kind} {name}…")
            run(self.service.create, lambda _: self._created(kind, name), kind, body)
            return
        self.message.emit(f"Saving {kind} {name}…")
        run(self.service.replace, lambda _: self._saved(kind, name), kind, body)

    def _created(self, kind, name):
        self.message.emit(f"Created {kind} {name}")
        self.refresh()

    DELETE_NOTES = {
        "CustomResourceDefinition": "Every object of this kind in the cluster is deleted with it.",
        "Deployment": "Its pods are removed by the garbage collector; the Service and other objects stay.",
        "StatefulSet": "Its pods are removed; their volume claims stay unless deleted separately.",
        "ReplicaSet": "Its pods are removed unless a Deployment owns the ReplicaSet and creates a new one.",
        "ClusterRole": "Bindings that refer to it stop granting anything; aggregated roles are rebuilt by the controller.",
        "Role": "Bindings that refer to it stop granting anything.",
        "ServiceAccount": "Pods that use it can no longer be created, and its tokens stop working.",
        "RoleBinding": "Its subjects lose the access this binding gave them.",
        "ClusterRoleBinding": "Its subjects lose the access this binding gave them.",
        "HorizontalPodAutoscaler": "The workload keeps its current number of replicas and no longer follows the load.",
        "PodDisruptionBudget": "Drains and evictions are no longer limited for the pods it covered.",
        "ResourceQuota": "The namespace is no longer limited by it.",
        "LimitRange": "New pods no longer get its defaults, and its minimums and maximums stop applying.",
    }

    def delete_resource(self, kind, row):
        """Delete one object after a Yes/No question (default No); the UID precondition guards against a replacement."""
        if not self._writable("delete objects"):
            return
        if kind == "CustomResourceDefinition":
            self._delete_crd(row)
            return
        where = f" in namespace {row.namespace}" if row.namespace else ""
        extra = care_warnings(kind, row.raw)
        note = "\n\n".join(n for n in [self.DELETE_NOTES.get(kind, ""), *extra] if n)
        propagation = None
        if kind == "Job":
            # A Job's pods outlive the Job unless asked; the user chooses, and Cancel is the default
            propagation = self._ask_job_pods(row, where)
            if propagation is None:
                return
        elif confirm.verb_question(self, f"Delete {kind}", f"Cluster: {self.cluster_label()}\nDelete {kind} {row.name}{where}?" + (f"\n{note}" if note else ""), QMessageBox.Yes | QMessageBox.No,
                                  QMessageBox.No, verb="Delete") != QMessageBox.Yes:
            return
        uid = (row.raw.get("metadata") or {}).get("uid")
        if not uid:
            self._on_error(f"{kind} UID is missing. Refresh the list before deleting.")
            return
        self.message.emit(f"Deleting {kind} {row.name}…")
        custom = self._custom_kinds.get(kind)
        if custom is not None:
            group, version, plural, namespaced = custom
            self._run(self.service.delete_custom, lambda _: self._deleted(kind, row.name), group, version, plural, namespaced,
                      row.namespace, row.name, uid)
            return
        self._run(self.service.delete_resource, lambda _: self._deleted(kind, row.name), kind, row.name, row.namespace, uid,
                  propagation)

    @staticmethod
    def job_pods_choice_text(name, pods):
        """The question asked before a Job is deleted, as one text (kept apart so it can be read and tested)."""
        return (f"Delete the Job {name}?\n\n"
                f"Its pods are not removed with it unless you say so. Pods that are still running keep running, and "
                f"finished pods stay until someone deletes them.\n\n"
                f"  Job and its pods: deletes the Job and every pod it owns ({pods}).\n"
                f"  Job only: deletes the Job; its pods stay.\n"
                f"  Cancel: nothing is deleted.")

    def _ask_job_pods(self, row, where):
        """Ask what happens to a Job's pods. Returns the propagation policy, or None to cancel. Cancel is the default button."""
        box = QMessageBox(QMessageBox.Question, "Delete Job", f"Cluster: {self.cluster_label()}\n" + self.job_pods_choice_text(
            f"{row.name}{where}", self._job_pod_count(row)), parent=self)
        with_pods = box.addButton("Job and its pods", QMessageBox.DestructiveRole)
        job_only = box.addButton("Job only", QMessageBox.AcceptRole)
        cancel = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is with_pods:
            return "Background"
        if clicked is job_only:
            return "Orphan"
        return None

    def _job_pod_count(self, row):
        """How many pods the Job's status counts (a best effort; the pods themselves are not listed here)."""
        count = (row.raw.get("status") or {}).get("active", 0) + (row.raw.get("status") or {}).get("succeeded", 0) + (
            row.raw.get("status") or {}).get("failed", 0)
        return str(count)  # what the Job status counts: its active, succeeded and failed pods

    def _delete_crd(self, row):
        """Deleting a CustomResourceDefinition deletes every object of its type in the cluster. Count them first, ask once with
        the count, then show them in a scrollable list and ask again (#503)."""
        spec = row.raw.get("spec") or {}
        names = spec.get("names") or {}
        group, plural = spec.get("group"), names.get("plural")
        kind = names.get("kind") or row.name
        versions = spec.get("versions") or []
        version = (next((v.get("name") for v in versions if v.get("storage")), None)
                   or next((v.get("name") for v in versions if v.get("served")), None)
                   or (versions[0].get("name") if versions else None))
        namespaced = spec.get("scope") == "Namespaced"
        if not (group and plural and version):
            self._on_error(f"{row.name} does not say which group, version and plural it uses; nothing was deleted.")
            return
        if not (row.raw.get("metadata") or {}).get("uid"):
            self._on_error("CustomResourceDefinition UID is missing. Refresh the list before deleting.")
            return
        self.message.emit(f"Counting {kind} objects before deleting {row.name}…")
        self._run(self.service.list_custom_objects,
                  lambda objects: self._confirm_crd_delete(row, kind, objects),
                  group, version, plural, namespaced, on_error=self._on_error)

    def _confirm_crd_delete(self, row, kind, objects):
        count = len(objects)
        if confirm.verb_question(self, "Delete CustomResourceDefinition", f"Cluster: {self.cluster_label()}\nDeleting {row.name} deletes all {count} {kind} object"
                                f"{'s' if count != 1 else ''} in the cluster, in every namespace.\n\nNext: the list of them, "
                                "and a second question.", QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb="Delete") != QMessageBox.Yes:
            return
        listed = [(o.namespace, o.name, (o.raw.get("metadata") or {}).get("creationTimestamp", "")) for o in objects]
        dialog = CrdDeleteDialog(kind, row.name, listed, self)
        if dialog.exec() != QDialog.Accepted:
            return
        uid = (row.raw.get("metadata") or {}).get("uid")
        self.message.emit(f"Deleting CustomResourceDefinition {row.name}…")
        self._run(self.service.delete_resource, lambda _: self._deleted("CustomResourceDefinition", row.name),
                  "CustomResourceDefinition", row.name, row.namespace, uid)

    def _deleted(self, kind, name):
        self.result.emit(f"Deleted {kind} {name}")
        self.refresh()

    def scale_resource(self, kind, row):
        if not self._writable("scale workloads"):
            return
        current = (row.raw.get("spec") or {}).get("replicas", 1)
        text, ok = QInputDialog.getText(
            self, f"Scale {kind}",
            f"New replicas for {row.name} (now {current}):\n\nEnter a number, or change the current count:\n"
            "*2 double   /2 halve (rounds up)   +2 add two   -2 remove two", text=str(current))
        if not ok:
            return
        try:
            n = parse_scale(text, current)
        except ValueError as e:
            QMessageBox.warning(self, "Scale", str(e))
            return
        self.message.emit(f"Scaling {kind} {row.name} to {n}…")
        self._run(self.service.scale, lambda _: self._scaled(kind, row, current, n), kind, row.name, row.namespace, n)

    RESTART_NOTE = ("Restart replaces the pods one by one with the workload's own update strategy "
                    "(like kubectl rollout restart). Pods are recreated, so connections to them are dropped.")

    def restart_resource(self, kind, row):
        if not self._writable("restart workloads"):
            return
        if QMessageBox.question(self, f"Restart {kind}", f"Cluster: {self.cluster_label()}\nRestart {kind} {row.namespace}/{row.name}?\n\n"
                                f"{self.RESTART_NOTE}", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.message.emit(f"Restarting {kind} {row.name}…")
        self._run(self.service.restart, lambda _: self._restarted(kind, row.name), kind, row.name, row.namespace)

    def workload_action(self, action, kind, row):
        """Disable / Enable a Deployment or DaemonSet; set or restore an autoscaler's min/max replicas."""
        if not self._writable("change workloads"):
            return
        name = f"{row.namespace}/{row.name}"

        def confirmed(title, text):
            return QMessageBox.question(self, title, f"Cluster: {self.cluster_label()}\n{text}",
                                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

        def run(call, verb, *args):
            self._run(call, lambda _: self._saved(kind, row.name, verb), *args)

        selector = DisableSelector(self.label_settings.store)
        key, value = selector.key, selector.value
        if action == "disable":
            extra = " and scales it to 0 replicas" if kind == "Deployment" else ""
            if confirmed(f"Disable {kind}", f"Disable {kind} {name}?\n\nThis adds the node selector {key}={value}{extra}, "
                         "so its pods stop. A node that has this label would still run them.\n\nEnable… puts the old "
                         "settings back. A GitOps tool or Helm upgrade may undo this."):
                run(self.service.disable_workload, "Disabled", kind, row.name, row.namespace, key, value)
        elif action == "enable":
            if DISABLED_ANNOTATION in ((row.raw.get("metadata") or {}).get("annotations") or {}):
                note = "The settings from before Disable are put back."
            else:
                note = f"No saved settings, so this only removes the node selector {key}={value}."
                if kind == "Deployment" and (row.raw.get("spec") or {}).get("replicas") == 0:
                    note += " It also scales to 1 replica."
            if confirmed(f"Enable {kind}", f"Enable {kind} {name}?\n\n{note}"):
                run(self.service.enable_workload, "Enabled", kind, row.name, row.namespace, key, value)
        elif action == "hpa-replicas":
            spec = row.raw.get("spec") or {}
            bounds = self._ask_bounds(row, spec.get("minReplicas", 1), spec.get("maxReplicas", 1))
            if bounds:
                run(self.service.set_hpa_bounds, "Saved", row.name, row.namespace, *bounds)
        elif action == "hpa-restore":
            previous = previous_bounds(row.raw)
            if previous and confirmed("Restore replicas", f"Set {name} back to minimum {previous[0]}, maximum {previous[1]}?"):
                run(self.service.restore_hpa_bounds, "Restored", row.name, row.namespace)

    def _ask_bounds(self, row, minimum, maximum):
        """(min, max) chosen by the user, or None."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Set min/max replicas")
        form = QFormLayout(dialog)
        form.addRow(QLabel(f"Cluster: {self.cluster_label()}\n{row.namespace}/{row.name}"))
        low, high = QSpinBox(), QSpinBox()
        for box, value in ((low, minimum), (high, maximum)):
            box.setRange(1, 1_000_000)
            box.setValue(value)
        low.valueChanged.connect(lambda v: high.setValue(max(v, high.value())))
        high.valueChanged.connect(lambda v: low.setValue(min(v, low.value())))
        form.addRow("Minimum replicas", low)
        form.addRow("Maximum replicas", high)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        accepted = dialog.exec() == QDialog.Accepted
        dialog.deleteLater()
        return (low.value(), high.value()) if accepted else None

    def show_rollout_history(self, kind, row):
        """The revisions of a Deployment, with a way back to an earlier one. Looking is always allowed; rolling back is not
        on a read-only cluster."""
        self.message.emit(f"{self.cluster_label()}: reading the rollout history of {row.name}…")
        self._run(self.service.deployment_history, lambda revisions: self._history_ready(row, revisions), row.namespace, row.name)

    def rollout_dialog(self, row, revisions):
        dialog = RolloutDialog(self.context, f"{row.namespace}/{row.name}", revisions, can_change=not self.read_only, parent=self)
        dialog.rollback_requested.connect(lambda revision: self._rollback(row, revision, dialog))
        return dialog

    def _history_ready(self, row, revisions):
        dialog = self.rollout_dialog(row, revisions)
        dialog.exec()
        dialog.deleteLater()

    def _rollback(self, row, revision, dialog):
        if not self._writable("roll back workloads"):
            return
        images = ", ".join(revision["images"]) or "(no images)"
        if QMessageBox.question(
                dialog, "Roll back", f"Cluster: {self.cluster_label()}\nRoll back {row.namespace}/{row.name} to revision {revision['revision']}?\n\n"
                f"Images: {images}\n\nThe pod template of that revision is put back, which starts a normal rollout "
                "(pods are replaced one by one) and becomes a new revision.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        key = (row.namespace, row.name)
        if key in self._rolling_back:  # a second click while the first rollback runs is ignored
            return
        self._rolling_back.add(key)
        dialog.show_status("Rolling back…")

        def finished():
            self._rolling_back.discard(key)

        def done(_):
            finished()
            self.message.emit(f"Rolled {row.name} back to revision {revision['revision']}")
            dialog.show_status(f"✔ Rolled back to revision {revision['revision']}; the pods are being replaced.")
            self.refresh()
            self._run(self.service.deployment_history, dialog.set_revisions, row.namespace, row.name,
                      on_error=dialog.show_error)
        self._run(self.service.rollback_deployment, done, row.namespace, row.name, revision["name"],
                  on_error=lambda msg: (finished(), dialog.show_error(msg)))

    def _cronjob_action(self, action, row):
        """CronJob right-click: Run now (a Job made from its template, like `kubectl create job --from`), Suspend and Resume."""
        if not self._writable("run or suspend CronJobs"):
            return
        name = f"{row.namespace}/{row.name}"
        if action == "cronjob-run":
            if QMessageBox.question(self, "Run CronJob now", f"Cluster: {self.cluster_label()}\nStart one Job now from CronJob {name}?\n\n"
                                    "The schedule is not changed. The Job runs even if the CronJob is suspended.",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self.message.emit(f"Starting a Job from {row.name}…")
            self._run(self.service.trigger_cronjob, lambda job: self._saved("Job", job, "Started"), row.name, row.namespace)
        elif action in ("cronjob-suspend", "cronjob-resume"):
            suspend = action == "cronjob-suspend"
            if suspend and QMessageBox.question(self, "Suspend CronJob", f"Cluster: {self.cluster_label()}\nSuspend CronJob {name}? "
                                                "No new Jobs start until it is resumed; running Jobs continue.",
                                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self.message.emit(f"{'Suspending' if suspend else 'Resuming'} {row.name}…")
            self._run(self.service.set_cronjob_suspended, lambda _: self._saved("CronJob", row.name, "Suspended" if suspend else "Resumed"), row.name, row.namespace, suspend)

    def _restarted(self, kind, name):
        self.result.emit(f"Restarted {kind} {name}: the pods are being replaced")
        self.refresh()

    # ---- bulk actions (several rows selected) ---------------------------
    @staticmethod
    def _names(rows, limit=10):
        shown = [f"{ns}/{r.name}" if (ns := getattr(r, "namespace", "")) else r.name for r in rows[:limit]]
        if len(rows) > limit:
            shown.append(f"…and {len(rows) - limit} more")
        return "\n".join(shown)

    def bulk_action(self, kind, action, rows):
        """Apply one action to every selected row. Each row is confirmed once as a group and run in one worker;
        a failure on one row does not stop the others."""
        if not self._writable("change several objects at once"):
            return
        n = len(rows)
        names = self._names(rows)
        if action == "drain" and kind == "Node":
            self.drain_nodes(rows)
        elif action == "scale":
            olds = {id(r): (r.raw.get("spec") or {}).get("replicas", 1) for r in rows}
            text, ok = QInputDialog.getText(
                self, f"Scale {counted(n, kind)}",
                f"New replicas for each of the {counted(n, kind)}:\n{names}\n\n"
                "Enter a number, or change each one relative to its own count:\n"
                "*2 double   /2 halve (rounds up)   +1 add one   -1 remove one", text=str(olds[id(rows[0])]))
            if not ok:
                return
            try:
                news = {id(r): parse_scale(text, olds[id(r)]) for r in rows}
            except ValueError as e:
                QMessageBox.warning(self, "Scale", str(e))
                return
            self._bulk(f"Scaling {counted(n, kind)} ({text.strip()})", rows,
                       lambda r: self.service.scale(kind, r.name, r.namespace, news[id(r)]),
                       lambda r: self._scaled(kind, r, olds[id(r)], news[id(r)]), refresh=False)
        elif action == "restart":
            if QMessageBox.question(self, f"Restart {plural_label(kind)}", f"Cluster: {self.cluster_label()}\nRestart {counted(n, kind)}?\n\n{names}\n\n"
                                    f"{self.RESTART_NOTE}", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self._bulk(f"Restarting {counted(n, kind)}", rows, lambda r: self.service.restart(kind, r.name, r.namespace))
        elif action == "delete" and kind == "CustomResourceDefinition":
            self._on_error("Delete CustomResourceDefinitions one at a time: each one counts and lists its objects first.")
        elif action == "delete" and (kind in DELETABLE_KINDS or kind in self._custom_kinds):
            missing = [r.name for r in rows if not (r.raw.get("metadata") or {}).get("uid")]
            if missing:
                self._on_error(f"{kind} UID is missing for: " + ", ".join(missing) + ". Refresh the list first.")
                return
            flagged = [r.name for r in rows if care_warnings(kind, r.raw)]
            care = (f"\n\nTake care: {len(flagged)} of them are default (system) objects, feed an aggregated role "
                    f"(admin/edit/view) or grant cluster-admin:\n{self._names([r for r in rows if r.name in flagged])}"
                    ) if flagged else ""
            if confirm.verb_question(self, f"Delete {plural_label(kind)}", f"Cluster: {self.cluster_label()}\nDelete {counted(n, kind)}?\n\n{names}{care}",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb="Delete") != QMessageBox.Yes:
                return
            custom = self._custom_kinds.get(kind)
            if custom is None:
                delete = lambda r: self.service.delete_resource(kind, r.name, r.namespace, r.raw["metadata"]["uid"])
            else:
                group, version, plural, namespaced = custom
                delete = lambda r: self.service.delete_custom(group, version, plural, namespaced, r.namespace, r.name,
                                                              r.raw["metadata"]["uid"])
            self._bulk(f"Deleting {counted(n, kind)}", rows, delete)
        elif action in ("terminate", "force-terminate"):
            force = action == "force-terminate"
            note = "\nForce uses zero grace period; finalizers still apply." if force else "\nController-managed pods will be recreated."
            if confirm.verb_question(self, "Terminate pods", f"Cluster: {self.cluster_label()}\n"
                                    f"{'Force terminate' if force else 'Terminate'} {n} pods?{note}\n\n{names}",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb="Force terminate" if force else "Terminate") != QMessageBox.Yes:
                return
            self._bulk(f"Terminating {n} pods", rows,
                       lambda r: self.service.delete_pod(r.name, r.namespace, force, uid=_uid_of(r)))
        elif action in ("cordon", "uncordon"):
            verb = action.capitalize()
            if QMessageBox.question(self, f"{verb} nodes", f"Cluster: {self.cluster_label()}\n{verb} {n} nodes?\n\n{names}",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self._bulk(f"{verb} {n} nodes", rows, lambda r: self.service.cordon_node(r.name, action == "cordon"))
        elif action in ("delete-node", "force-delete-node"):
            force = action == "force-delete-node"
            missing = [r.name for r in rows if not (r.raw.get("metadata") or {}).get("uid")]
            if missing:
                self._on_error("Node UID is missing for: " + ", ".join(missing) + ". Refresh the Nodes view first.")
                return
            if confirm.verb_question(self, "Delete nodes", f"Cluster: {self.cluster_label()}\n{'Force delete' if force else 'Delete'} {n} Kubernetes Nodes?\n\n{names}\n\n"
                "Drain them first. This does not terminate the underlying machines; "
                f"running kubelets may register them again.{chr(10) + 'Force uses zero grace period; finalizers still apply.' if force else ''}",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb="Force delete" if force else "Delete") != QMessageBox.Yes:
                return
            self._bulk(f"Deleting {n} nodes", rows, lambda r: self.service.delete_node(
                r.name, r.raw["metadata"]["uid"], *((True,) if force else ())))

    def _bulk(self, title, rows, call, on_each=None, refresh=True):
        """Run call(row) for every row in one background worker, then report successes and failures together."""
        self.message.emit(f"{title}…")

        def work():
            failed = []
            for r in rows:
                try:
                    call(r)
                except Exception as e:  # keep going; report every failure at the end
                    failed.append((r, f"{type(e).__name__}: {e}"))
            return failed

        def done(failed):
            bad = {id(r) for r, _ in failed}
            if on_each:
                for r in rows:
                    if id(r) not in bad:
                        on_each(r)
            self.result.emit(f"{self.context}: {title}: {len(rows) - len(failed)} succeeded, {len(failed)} failed")
            if failed:
                lines = [f"{getattr(r, 'namespace', '') + '/' if getattr(r, 'namespace', '') else ''}{r.name}: {brief(m)}"
                         for r, m in failed]
                for (_row, raw), line in zip(failed, lines):
                    self.activity.add(False, f"{title}: {line}", raw)
                shown = lines[:10] + ([f"…and {len(lines) - 10} more (all of them are in View > Operations > Activity)"]
                                      if len(lines) > 10 else [])
                QMessageBox.warning(self, "Some actions failed", f"{self.context}\n\n" + "\n".join(shown))
            if refresh or failed:
                self.refresh()

        self._run(work, done)

    def _scaled(self, kind, row, old, new):
        self.result.emit(f"Scaling {kind} {row.name}: {old} → {new}")
        self.open_scale_monitor(kind, row, old, new)
        self.refresh()

    def open_scale_monitor(self, kind, row, old, new):
        """Track a scale in the bottom dock; scaling the same workload again restarts its existing monitor."""
        key = ("scale", kind, row.namespace, row.name)
        for i in range(self.log_tabs.count()):
            view = self.log_tabs.widget(i)
            if getattr(view, "key", None) == key:
                view.restart(old, new)
                self.log_tabs.setCurrentIndex(i)
                self._show_log_dock()
                return view
        mon = ScaleMonitor(self._run, self.service, kind, row.name, row.namespace, old, new)
        mon.key = key
        mon.finished.connect(lambda state, text: self._scale_finished(kind, row.name, text))
        mon.polled.connect(lambda: self._reload_scaled(kind))
        self.log_tabs.setCurrentIndex(self.log_tabs.addTab(mon, f"Scale: {row.name}"))
        self._show_log_dock()
        return mon

    def _reload_scaled(self, kind):
        """Keep the workload and pod lists live while a scale is in flight (only tabs that are open)."""
        open_keys = self.open_keys()
        for key in (KIND_VIEW[kind], "pods"):
            if key in open_keys:
                self.load_view(key)

    def _scale_finished(self, kind, name, text):
        self.message.emit(f"{kind} {name}: {text}")
        self.refresh()

    def node_action(self, action, row):
        if action != "node-pods" and not self._writable("change nodes or open a shell on one"):
            return
        if action == "node-pods":
            self.open_node_pods(row.name, row)
            self._show_detail_row(self.node_table, row)
        elif action in ("cordon", "uncordon"):
            verb = "Cordon" if action == "cordon" else "Uncordon"
            effect = "Prevent new pods from scheduling here." if action == "cordon" else "Allow new pods to schedule here."
            if QMessageBox.question(self, f"{verb} node",
                                    f"Cluster: {self.cluster_label()}\n{verb} node {row.name}?\n{effect}",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self.message.emit(f"{verb} node {row.name}…")
            self._run(self.service.cordon_node, lambda _: self._node_changed(row.name, verb + " completed"),
                      row.name, action == "cordon")
        elif action in ("delete-node", "force-delete-node"):
            force = action == "force-delete-node"
            verb = "Force delete" if force else "Delete"
            warning = "Force uses zero grace period; finalizers still apply.\n" if force else ""
            if confirm.verb_question(self, "Delete node", f"Cluster: {self.cluster_label()}\n{verb} Kubernetes Node {row.name}?\n"
                "Drain the node first. This does not terminate the underlying machine; "
                f"a running kubelet may register it again.\n{warning}",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb=verb) != QMessageBox.Yes:
                return
            uid = (row.raw.get("metadata") or {}).get("uid")
            if not uid:
                self._on_error("Node UID is missing. Refresh the Nodes view before deleting.")
                return
            self.message.emit(f"Deleting node {row.name}…")
            args = (row.name, uid, True) if force else (row.name, uid)
            self._run(self.service.delete_node, lambda _: self._node_changed(row.name, "Deleted"), *args)
        elif action == "drain":
            self.drain_nodes([row])
        elif action == "node-shell":
            info = (row.raw.get("status") or {}).get("nodeInfo") or {}
            if info.get("operatingSystem") == "windows":
                self._on_error("nsenter requires a Linux node.")
                return
            dialog = NodeShellDialog(self.context, row.name, self)
            if dialog.exec() != QDialog.Accepted:
                return
            argv = node_shell_args(self.context, row.name, dialog.namespace.text().strip(), dialog.image.text().strip(),
                                   kubeconfig=self.kubeconfig)
            self._launch_terminal(argv, f"Opened node shell: {row.name}")

    def drain_nodes(self, rows):
        """One options dialog and one kubectl drain for the selected nodes, including previews and overlap protection."""
        if not rows or not self._writable("drain nodes"):
            return
        nodes = tuple(dict.fromkeys(row.name for row in rows))
        for i in range(self.log_tabs.count()):
            existing = self.log_tabs.widget(i)
            if set(nodes).intersection(getattr(existing, "drain_nodes", ())) and not existing._done:
                self.log_tabs.setCurrentIndex(i)
                self._show_log_dock()
                self.message.emit("A selected node is already being drained; see the running drain before starting another.")
                return
        loader = getattr(self.service, "drain_preview_data", None)

        def preview():
            pods, budgets, unread = [], {}, False
            for node in nodes:
                node_pods, node_budgets = loader(node)
                pods.extend(node_pods)
                unread = unread or node_budgets is None
                for budget in node_budgets or ():
                    meta = budget.get("metadata") or {}
                    budgets[(meta.get("namespace", ""), meta.get("name", ""))] = budget
            return pods, None if unread else list(budgets.values())

        dialog = DrainDialog(self.context, nodes, self, kubeconfig=self.kubeconfig,
                             preview_loader=(lambda ok, bad: self._run(preview, ok, on_error=bad)) if loader else None)
        if dialog.exec() != QDialog.Accepted:
            return
        for node in nodes:
            self.record_change("drain", node)
        view = CommandView(dialog.command(), variables=self.process_variables())
        view.key = ("drain", nodes[0] if len(nodes) == 1 else nodes)
        view.drain_nodes = nodes
        title = nodes[0] if len(nodes) == 1 else f"{len(nodes)} nodes"
        view.completed.connect(lambda success: self._node_changed(
            title, "Drain completed" if success else "Drain failed or stopped; see activity"))
        self.log_tabs.setCurrentIndex(self.log_tabs.addTab(view, f"Drain: {title}"))
        self._show_log_dock()
        self.message.emit(f"Draining {title}…")
        view.start()

    def _node_changed(self, name, message):
        if self._closed:
            return
        self.result.emit(f"{self.context} / {name}: {message}")
        self.refresh()
        if self._node_bars and self.foreground_key() != "nodes":  # keep the node action bars current (cordoned, gone)
            self.load_view("nodes")

    def _node_row(self, name):
        return next((r for r in self.node_table.model.rows if r.name == name), None)

    def _node_bar_action(self, action, node):
        row = self._node_row(node) or self._node_bars[node][1]
        if row is None:
            self._on_error(f"Node {node} is not loaded. Open the Nodes list first.")
            return
        self.node_action(action, row)

    def open_node_pods(self, node, row=None):
        key = f"node-pods:{node}"
        if key in self.views:
            bar = self._node_bars[node][0]
            bar.set_row(self._node_row(node) or row, gone=False)
        else:
            table = ResourceTable(POD_COLUMNS, "Pod", customizable=True)
            table.set_page_title(f"Pods on {node}")
            table.customize_requested.connect(self.customize_requested)
            bar = NodeActionBar(node)
            bar.set_row(self._node_row(node) or row, gone=False)
            bar.action_requested.connect(lambda action, n=node: self._node_bar_action(action, n))
            self._node_bars[node] = (bar, row)
            table.set_header_widget(bar)
            table.set_label_columns(self.label_settings.labels("Pod"), self.label_settings.headers("Pod"),
                                    self.label_settings.layout("Pod"))
            self._hook_table(table)
            self._wire_workload_navigation(table)
            table.enable_saved_filters(SavedFilters(self.label_settings.store), self.context)
            table.view_key = key
            table.filter.setPlaceholderText(f"Filter pods on {node} (all namespaces)…")
            table.selected.connect(lambda row, t=table: self._show_detail_row(t, row))
            table.edit_requested.connect(self.edit_resource)
            table.duplicate_requested.connect(self.copy_resource)
            table.action_requested.connect(self.pod_action)
            table.permission_check = self.permission_for
            table.port_forward_requested.connect(self.start_port_forward)
            table.copy_files_requested.connect(self.copy_files)
            table.goto_requested.connect(self.go_to)
            table.bulk_requested.connect(self.bulk_action)
            self._wire_pod_list_extras(table)
            self.views[key] = (table, f"Pods: {node} (all namespaces)")
            self.loaders[key] = (lambda _, **options: self.service.list_node_pods(node, **options), False,
                                 lambda rows, t=table, b=bar: (t.set_rows(rows), b.set_pods(rows)))
            self._wire_api_filter(table)
            self._wire_refresh(table)
        self.open_view(key)

    def pod_action(self, action, row):
        if action == "containers":
            self.open_pod_tab(row)
            return
        if action == "browse-files":  # looking only, so read-only mode allows it
            self.browse_files(row)
            return
        if action in ("terminate", "force-terminate", "shell", "attach", "debug", "remove-debug") and not self._writable(
                "terminate pods or open a shell in them"):
            return
        if action == "debug":
            self.debug_pod(row)
            return
        if action == "remove-debug":
            self.remove_debug_containers(row)
            return
        if action in ("terminate", "force-terminate"):
            force = action == "force-terminate"
            verb = "Force terminate" if force else "Terminate"
            warning = ("\nForce removes the pod with zero grace period. Its processes may keep running "
                       "until the kubelet catches up; finalizers still apply.") if force else ""
            ok = confirm.verb_question(self, "Terminate pod", f"Cluster: {self.cluster_label()}\n{verb} pod {row.namespace}/{row.name}? "
                                      f"Controller-managed pods will be recreated.{warning}",
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb=verb)
            if ok != QMessageBox.Yes:
                return
            self.message.emit(f"Terminating {row.name}…")
            args = (row.name, row.namespace, force, _uid_of(row))
            self._run(self.service.delete_pod, lambda _: self._saved("Pod", row.name, "Terminated"), *args)
            return
        containers = [c[0] for c in pod_containers(row.raw)]
        if action == "logs":
            self.open_logs(row, containers)
            return
        container = None
        if len(containers) > 1:
            container, ok = QInputDialog.getItem(self, "Container", "Container:", containers, 0, False)
            if not ok:
                return
        argv = kubectl_args(action, self.context, row.namespace, row.name, container, kubeconfig=self.kubeconfig)
        self._launch_terminal(argv, f"Opened {action}: {row.name}")

    def debug_pod(self, row):
        """Right-click > Debug (ephemeral container)…: ask for an image, then `kubectl debug -it` in a terminal. It adds a container
        to the pod (cannot be undone), so a read-only cluster refuses it (checked in pod_action)."""
        dialog = DebugDialog(self.context, f"{row.namespace}/{row.name}", [c[0] for c in pod_containers(row.raw)], self)
        accepted = dialog.exec() == QDialog.Accepted
        image, target = dialog.values()
        dialog.deleteLater()
        if not accepted or not image:
            return
        argv = debug_args(self.context, row.namespace, row.name, image, target, kubeconfig=self.kubeconfig)
        self.record_change("debug container", f"{row.namespace}/{row.name} {image}")
        self._launch_terminal(argv, f"Opened debug: {row.name}")

    def remove_debug_containers(self, row):
        """Kubernetes cannot remove an ephemeral container from a running pod, so the only way to get rid of it is to replace the
        pod. That is offered only for a pod that has a controller (which makes the new one); a bare pod would be lost."""
        owners = (row.raw.get("metadata") or {}).get("ownerReferences") or []
        if not any(o.get("controller") for o in owners):
            QMessageBox.information(self, "Remove debug containers", f"Cluster: {self.cluster_label()}\nPod {row.namespace}/{row.name} has no "
                                    "controller, so deleting it would lose it for good.\n\nKubernetes cannot remove a debug container "
                                    "from a running pod; recreate the pod yourself if you want it gone.")
            return
        names = ", ".join(c.get("name", "?") for c in (row.raw.get("spec") or {}).get("ephemeralContainers") or [])
        ok = confirm.verb_question(self, "Remove debug containers", f"Cluster: {self.cluster_label()}\nKubernetes cannot remove a debug container "
                                  f"({names}) from a running pod. Recreate pod {row.namespace}/{row.name}: it is deleted so its controller creates a "
                                  "fresh one without it?\n\nThe pod's processes stop and restart; connections drop.",
                                  QMessageBox.Yes | QMessageBox.No, QMessageBox.No, verb="Recreate pod")
        if ok != QMessageBox.Yes:
            return
        self.message.emit(f"Replacing {row.name}…")
        self._run(self.service.delete_pod, lambda _: self._saved("Pod", row.name, "Deleted"), row.name, row.namespace,
                  False, _uid_of(row))

    def process_variables(self):
        """What the enabled plugins add to the environment of the kubectl, helm and terminal processes of this cluster (for
        example the AWS profile or keys); {} without plugins. Call it on the GUI thread, when the process starts."""
        return self.plugins.process_environment(self.context) if self.plugins is not None else {}

    def _launch_terminal(self, argv, message, title=None):
        """Open an interactive kubectl session in the configured terminal."""
        if self.terminal_settings.embedded:
            reason = embedded_terminal.unavailable_reason()
            if not reason and self.open_embedded_terminal(argv, message, title):
                return
            if reason:
                answer = QMessageBox.question(
                    self,
                    "Embedded terminal unavailable",
                    "The embedded terminal cannot be used because its required components are unavailable.\n\n"
                    f"Reason: {reason}\n\n"
                    "Install the missing components (usually with `pip install PySide6-Addons`; Windows also needs "
                    "`pip install pywinpty`) and restart Klotse.\n\nUse the external terminal instead?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes,
                )
                if answer != QMessageBox.Yes:
                    return
        variables = self.process_variables()
        self._run(open_terminal, lambda _: self.message.emit(message), argv,
                  self.terminal_settings.mac_terminal, *([variables] if variables else []))

    def open_embedded_terminal(self, argv, message, title=None, session_factory=None):
        """A session in its own window (with a button to dock it into the cluster window); False when it could not start (the
        caller then uses the external terminal)."""
        name = title or message.replace("Opened ", "")
        variables = self.process_variables()
        if session_factory is None and variables:
            def session_factory(argv, cols, rows):
                return embedded_terminal.make_session(argv, cols, rows, variables)
        kwargs = {"session_factory": session_factory} if session_factory is not None else {}
        try:
            tab = embedded_terminal.TerminalTab(name, argv, **kwargs)
        except Exception:  # noqa: BLE001 - QtWebEngine trouble: use the external terminal
            return False
        if not tab.start():
            tab.deleteLater()
            return False
        host = embedded_terminal.TerminalHost(f"{self.context}: {name}", tab, self)
        host.closed.connect(lambda h=host: self._terminal_hosts.remove(h) if h in self._terminal_hosts else None)
        self._terminal_hosts.append(host)
        host.show(near=self)  # its own window; the button in it docks it into this cluster window
        self.message.emit(message)
        return True

    def open_pod_tab(self, row):
        """Open (or focus) a tab for one pod: its containers, with Logs / Shell / Attach per container."""
        key = f"pod:{row.namespace}/{row.name}"
        if key in self._pod_tabs:
            tab = self._pod_tabs[key]
            tab["uid"] = (row.raw.get("metadata") or {}).get("uid")
            tab["available"] = bool(tab["uid"])
            # Explicitly reopening from the list accepts this identity and invalidates older reads of the tab.
            self._load_serial[key] = self._load_serial.get(key, 0) + 1
            self._loading.discard(key)
            self._pending_loads.discard(key)
            tab["table"].set_rows(container_rows(row.raw))
            self._set_pod_tab(key, row)
            self.open_view(key)
            return
        table = ResourceTable(CONTAINER_COLUMNS, "Container", editable=False)
        table.set_page_title(f"Containers in {row.name}")
        table.view_key = key
        table.refresh_requested.connect(lambda k=key: self.load_view(k))  # the heading's Refresh button, as F5
        bar = PodActionBar()
        table.set_header_widget(bar)
        table.selected.connect(lambda row, t=table: self._show_detail_row(t, row))
        uid = (row.raw.get("metadata") or {}).get("uid")
        self._pod_tabs[key] = {"row": row, "uid": uid, "available": bool(uid), "bar": bar, "table": table}
        table.set_rows(container_rows(row.raw))
        table.action_requested.connect(
            lambda action, container, k=key: self._pod_container_action(k, action, container.name))
        bar.action_requested.connect(lambda action, k=key: self._pod_tab_action(k, action))
        self.views[key] = (table, f"Pod: {row.name}")

        def fetch(_namespace):
            try:
                return self.service.read_pod(row.name, row.namespace)
            except ApiException as e:
                if e.status == 404:
                    return None  # deleted or replaced
                raise

        self.loaders[key] = (fetch, False, lambda fresh, k=key: self._set_pod_tab(k, fresh))
        self._set_pod_tab(key, row)
        self.open_view(key)

    def _set_pod_tab(self, key, row):
        tab = self._pod_tabs[key]
        uid = ((row.raw.get("metadata") or {}).get("uid") if row is not None else None)
        if not tab["available"] or not uid or uid != tab["uid"]:
            # Keep the selected identity and its last rows. An automatic refresh must never accept a replacement by name.
            tab["available"] = False
            tab["bar"].set_gone(tab["row"].name)
            tab["table"].view.setEnabled(False)
            return
        tab["row"] = row
        tab["bar"].set_row(row)
        tab["table"].view.setEnabled(True)
        tab["table"].set_rows(container_rows(row.raw))

    def _pod_container_action(self, key, action, container):
        tab = self._pod_tabs.get(key)
        if tab is not None and tab["available"]:
            self._container_action(action, tab["row"], container)

    def _pod_tab_action(self, key, action):
        if not self._pod_tabs[key]["available"]:
            return
        row = self._pod_tabs[key]["row"]
        if action == "edit":
            self.edit_resource("Pod", row)
        elif action == "copy":
            self.copy_resource("Pod", row)
        elif action == "port-forward":
            self.start_port_forward("Pod", row)
        elif action == "copy-files":
            self.copy_files(row)
        else:
            self.pod_action(action, row)

    def _container_action(self, action, row, container):
        if action == "logs":
            self.open_logs(row, [c[0] for c in pod_containers(row.raw)], container)
        elif not self._writable("open a shell in a container"):
            return
        else:
            argv = kubectl_args(action, self.context, row.namespace, row.name, container, kubeconfig=self.kubeconfig)
            self._launch_terminal(argv, f"Opened {action}: {row.name}/{container}")

    def new_namespace(self):
        if not self._writable("create namespaces"):
            return
        dlg = NamespaceDialog(self)
        if dlg.exec() != NamespaceDialog.Accepted:
            return
        name = dlg.result_body["metadata"]["name"]
        self.message.emit(f"Creating namespace {name}…")
        self._run(self.service.create_namespace, lambda _: self._saved("Namespace", name, "Created"), dlg.result_body)

    def _saved(self, kind, name, verb="Saved"):
        self.result.emit(f"{verb} {kind} {name}")  # also used after create
        self.refresh()

    # ---- connection / data ---------------------------------------------
    def _connect_failed(self, msg):
        self.state.emit("failed")
        self.failed.emit(msg)

    def _connected(self):
        self.state.emit("connected")
        self.message.emit(f"Connected to {self.cluster_label()}")
        if not self._opened_default:
            self._opened_default = True
            self._show_view("overview")  # refresh() below loads it
        self.refresh()
        self._ready = True
        if self.auto_action.isChecked():
            self._auto_timer.start()
            self._node_pods_timer.start()
        self._sync_watch()
        self._find_karpenter()
        self._find_gateway()
        self._find_crd_groups()
        self._load_permissions()

    def refresh(self):
        """Reload the foreground tab plus the namespace list that feeds the toolbar filter.
        Background tabs are not loaded; they reload when they come to the front."""
        for key in dict.fromkeys(["namespaces", self.foreground_key()]):
            if key in self.loaders:
                self.load_view(key)

    def load_scoped(self):
        key = self.foreground_key()
        if key in self.loaders and self.loaders[key][1]:
            self.load_view(key)
        self._sync_watch()  # the watch follows the namespace

    def _forget_several(self):
        """The user picked one namespace in the selector: the several-namespace choice ends."""
        self._chosen_namespaces = ()

    def _plain_namespace_chosen(self):
        """A plain click on a name (or on All namespaces) selects only that one (#525)."""
        self._chosen_namespaces = ()
        self._sync_checks()
        self._refresh_text()

    def _tick_namespace(self, name):
        """A tick in the box area adds or removes one name; the list stays open. Several names are listed together."""
        base = list(self._chosen_namespaces) or ([] if self.namespace() == ALL_NS else [self.namespace()])
        wanted = [n for n in base if n != name] if name in base else base + [name]
        picked = [n for n in self._ns_names if n in wanted]
        if not picked:
            self._apply_picked(ALL_NS)
        elif len(picked) == 1:
            self._apply_picked(picked[0])
        else:
            self._apply_picked(picked)

    def _apply_picked(self, picked):
        """Make `picked` (a name, All, or a list of names) the selection, then reload what it scopes."""
        names = [] if picked == ALL_NS else ([picked] if isinstance(picked, str) else list(picked))
        self._chosen_namespaces = tuple(names) if len(names) > 1 else ()
        target = ALL_NS if picked == ALL_NS else (names[0] if names else self.namespace())
        index = self.ns_combo.findText(target, Qt.MatchExactly)
        if index >= 0:
            self._setting_chosen = True
            try:
                self.ns_combo.setCurrentIndex(index)
            finally:
                self._setting_chosen = False
        self._sync_checks()
        self._refresh_text()
        if self._ready and not self._closed:
            self.load_view("pods")
            self.load_scoped()
            self._load_permissions()

    def _sync_checks(self):
        """The boxes show the selection: the chosen names, or the one selected name; All has no box."""
        model = self.ns_combo.model()
        chosen = set(self._chosen_namespaces) or ({self.namespace()} if self.namespace() != ALL_NS else set())
        for row in range(1, self.ns_combo.count()):
            item = model.item(row)
            if item is None:
                continue
            item.setCheckable(True)
            item.setCheckState(Qt.Checked if self.ns_combo.itemText(row) in chosen else Qt.Unchecked)

    def _display_text(self):
        """What the box shows: one name, All, or the several names separated by commas."""
        return ", ".join(self._chosen_namespaces) if self._chosen_namespaces else self.namespace()

    def _refresh_text(self):
        self.ns_combo.setEditText(self._display_text())

    def namespace(self):
        """The namespace chosen in the selector (ALL_NS for all). Not the text being typed."""
        return self.ns_combo.itemText(self.ns_combo.currentIndex()) or ALL_NS

    def namespaces(self):
        """The namespaces the lists read, as a tuple. The selector is single-choice for now, so this is one name or
        (ALL_NS,) for all of them. Several namespaces (#525) will return more names here."""
        return self._chosen_namespaces or (self.namespace(),)

    def set_namespace(self, name):
        index = self.ns_combo.findText(name, Qt.MatchExactly)
        if index >= 0:
            self.ns_combo.setCurrentIndex(index)
            self.ns_combo.setEditText(name)
        return index >= 0

    def choose_namespace(self, name):
        """A namespace picked from the command palette: change the selector and reload the list in front, as the
        selector itself does (set_namespace alone changes only the combo)."""
        if self.set_namespace(name):
            self.load_scoped()
        return self.namespace() == name

    def _sync_pin_button(self):
        name = self.namespace()
        pinnable = name != ALL_NS
        pinned = pinnable and self.pins.is_pinned(self.context, name)
        self.pin_button.setEnabled(pinnable)
        self.pin_button.setText("★" if pinned else "☆")
        description = (f"Unpin namespace {name}" if pinned else
                       (f"Pin namespace {name}: pinned namespaces are listed first" if pinnable else
                        "Choose a namespace to pin it"))
        self.pin_button.setToolTip(description)
        self.pin_button.setAccessibleName(description.split(":", 1)[0])

    def toggle_pin(self):
        """Pin or unpin the namespace in front for this cluster; pinned ones come first in the selector."""
        name = self.namespace()
        if name == ALL_NS:
            return
        try:
            self.pins.set_pinned(self.context, name, not self.pins.is_pinned(self.context, name))
        except OSError as e:
            QMessageBox.warning(self, "Klotse", str(e))
            return
        self._fill_namespace_combo(self._ns_names, name)

    def _fill_namespace_combo(self, names, keep):
        """All namespaces first, then the pinned ones (bold), then the rest; `keep` stays chosen."""
        self._ns_names = list(names)  # the cluster's own order, so unpinning puts a namespace back where it was
        pinned = [n for n in self.pins.pinned(self.context) if n in names]
        ordered = pinned + [n for n in names if n not in pinned]
        blocker = QSignalBlocker(self.ns_combo)
        self.ns_combo.clear()
        self.ns_combo.addItems([ALL_NS] + ordered)
        bold = QFont(self.ns_combo.font())
        bold.setBold(True)
        for i in range(len(pinned)):
            self.ns_combo.setItemData(i + 1, bold, Qt.FontRole)
        self.set_namespace(keep)
        del blocker
        self._sync_checks()
        self._sync_pin_button()

    def _reset_ns_text(self):
        """Typed text that is not a namespace is dropped when editing ends; the chosen one stays."""
        self._refresh_text()

    def _set_namespaces(self, rows):
        self.ns_table.set_rows(rows)
        names = [r.name for r in rows]
        previous = self.namespace()
        wanted, self.restore_namespace = self.restore_namespace, None
        if wanted in names or wanted == ALL_NS:  # the user's choice at the last exit, if that namespace still exists
            previous_choice = wanted
        else:
            previous_choice = previous
        keep = previous_choice if previous_choice in names or previous_choice == ALL_NS else ALL_NS  # missing: all namespaces
        self._fill_namespace_combo(names, keep)
        pending, self._overview_namespace_pending = self._overview_namespace_pending, None
        if pending:
            if self.set_namespace(pending):
                self.open_view("pods")
            else:
                self.message.emit(f"{self.cluster_label()}: namespace {pending} is not in the list")
        if keep != previous:
            self.load_scoped()
