"""AI SYSTEM panel: providers, models, lifecycle, hardware, resources, downloads."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...state import StatusSnapshot
from ..theme import MUTED
from ..widgets import Card, KeyValueList, Pill, StatTile, button, muted


class AiSystemView(QWidget):
    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge
        self._downloads: Dict[str, QProgressBar] = {}
        self._recommendations: List[Dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(14)

        header = QHBoxLayout()
        title = QLabel("AI SYSTEM")
        title.setObjectName("SectionTitle")
        self.status_pill = Pill("unknown", "dim")
        header.addWidget(title)
        header.addSpacing(10)
        header.addWidget(self.status_pill)
        header.addStretch(1)

        self.profile_combo = QComboBox()
        self.profile_combo.addItems(["lightweight", "balanced", "performance"])
        self.profile_combo.currentTextChanged.connect(self._profile_changed)
        header.addWidget(QLabel("profile"))
        header.addWidget(self.profile_combo)

        self.restart_ai = button("Restart AI", "Primary", "Re-run discovery, load a model and verify inference")
        self.restart_ai.clicked.connect(self._restart_ai)
        self.rescan = button("Rescan", "", "Probe every provider and model again")
        self.rescan.clicked.connect(self._rescan)
        self.unload = button("Unload model", "Ghost")
        self.unload.clicked.connect(self._unload)
        header.addWidget(self.rescan)
        header.addWidget(self.restart_ai)
        header.addWidget(self.unload)
        root.addLayout(header)

        stats = QGridLayout()
        stats.setHorizontalSpacing(14)
        self.tile_engine = StatTile("Engine")
        self.tile_model = StatTile("Active model")
        self.tile_lifecycle = StatTile("Lifecycle")
        self.tile_services = StatTile("Services")
        for index, tile in enumerate((self.tile_engine, self.tile_model, self.tile_lifecycle, self.tile_services)):
            card = Card()
            card.add_widget(tile)
            stats.addWidget(card, 0, index)
        root.addLayout(stats)

        body = QGridLayout()
        body.setHorizontalSpacing(14)
        body.setVerticalSpacing(14)

        providers_card = Card("PROVIDERS")
        self.providers_table = self._table(["Provider", "State", "Models", "Endpoint", "Version"])
        providers_card.add_widget(self.providers_table)
        provider_actions = QHBoxLayout()
        self.provider_enable = button("Enable / disable")
        self.provider_enable.clicked.connect(self._toggle_provider)
        self.provider_probe = button("Probe", "Ghost")
        self.provider_probe.clicked.connect(self._probe_provider)
        provider_actions.addWidget(self.provider_enable)
        provider_actions.addWidget(self.provider_probe)
        provider_actions.addStretch(1)
        providers_card.add_layout(provider_actions)
        body.addWidget(providers_card, 0, 0, Qt.AlignTop)

        models_card = Card("MODELS")
        self.models_table = self._table(["Model", "Provider", "Params", "Quant", "Context", "State"])
        models_card.add_widget(self.models_table)
        model_actions = QHBoxLayout()
        self.model_activate = button("Activate selected", "Primary")
        self.model_activate.clicked.connect(self._activate_model)
        model_actions.addWidget(self.model_activate)
        model_actions.addStretch(1)
        models_card.add_layout(model_actions)
        body.addWidget(models_card, 0, 1, Qt.AlignTop)
        root.addLayout(body, 3)

        lower = QGridLayout()
        lower.setHorizontalSpacing(14)

        hardware_card = Card("HARDWARE")
        self.hardware_list = KeyValueList()
        hardware_card.add_widget(self.hardware_list)
        lower.addWidget(hardware_card, 0, 0, Qt.AlignTop)

        resources_card = Card("RESOURCES")
        self.resources_list = KeyValueList()
        resources_card.add_widget(self.resources_list)
        lower.addWidget(resources_card, 0, 1, Qt.AlignTop)

        download_card = Card("NO COMPATIBLE MODEL? GET ONE")
        self.download_info = muted(
            "LOKI only offers models that fit this machine and always asks first."
        )
        download_card.add_widget(self.download_info)
        self.recommendations_host = QWidget()
        self.recommendations_layout = QVBoxLayout(self.recommendations_host)
        self.recommendations_layout.setContentsMargins(0, 0, 0, 0)
        self.recommendations_layout.setSpacing(8)
        download_card.add_widget(self.recommendations_host)
        self.download_progress = QProgressBar()
        self.download_progress.setRange(0, 100)
        self.download_progress.setVisible(False)
        download_card.add_widget(self.download_progress)
        self.download_note = muted("")
        download_card.add_widget(self.download_note)
        lower.addWidget(download_card, 0, 2, Qt.AlignTop)
        root.addLayout(lower, 2)

        self.bridge.statusChanged.connect(self.apply_status)
        self.bridge.downloadProgress.connect(self._on_download_progress)
        self.bridge.downloadFinished.connect(self._on_download_finished)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _table(headers: List[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setMinimumHeight(180)
        return table

    @staticmethod
    def _fill(table: QTableWidget, rows: List[List[str]]) -> None:
        table.setRowCount(len(rows))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                table.setItem(r, c, item)

    # ------------------------------------------------------------------ #
    def apply_status(self, snapshot: StatusSnapshot) -> None:
        self.status_pill.set_state(snapshot.system_status or "unknown")
        engine_state = "OFFLINE" if not snapshot.connected else ("READY" if snapshot.model_ready else "NO MODEL")
        self.tile_engine.set_value(f"{engine_state} · pid {snapshot.pid or '—'}")
        self.tile_model.set_value(snapshot.active_model or "none")
        self.tile_lifecycle.set_value(snapshot.lifecycle_state)
        self.tile_services.set_value(snapshot.services_summary)
        if snapshot.profile:
            if self.profile_combo.currentText() != snapshot.profile:
                self.profile_combo.blockSignals(True)
                self.profile_combo.setCurrentText(snapshot.profile)
                self.profile_combo.blockSignals(False)

        providers = [
            [
                str(p.get("display_name") or p.get("provider")),
                "DISABLED"
                if (p.get("metadata") or {}).get("disabled")
                else ("RUNNING" if p.get("reachable") else ("STOPPED" if p.get("installed") else "MISSING")),
                str(len(p.get("models") or [])),
                str(p.get("endpoint") or ""),
                str(p.get("version") or ""),
            ]
            for p in snapshot.providers
        ]
        self._fill(self.providers_table, providers)

        models = [
            [
                str(m.get("name") or m.get("id")),
                str(m.get("provider") or ""),
                str(m.get("parameter_count_human") or m.get("parameter_size") or ""),
                str(m.get("quantization") or ""),
                str(m.get("context_length") or ""),
                str(m.get("state") or ("loaded" if m.get("loaded") else "available")),
            ]
            for m in snapshot.models
        ]
        self._fill(self.models_table, models)

        self.hardware_list.set_rows([(line.split(":", 1)[0], line.split(":", 1)[1].strip()) for line in snapshot.hardware_lines if ":" in line] or [("hardware", "detecting…")])
        self.resources_list.set_rows(
            [
                ("RAM", snapshot.ram_text),
                ("VRAM", snapshot.vram_text),
                ("pressure", snapshot.pressure),
                ("engine process", snapshot.engine_rss_text),
                ("inference runtime", snapshot.runtime_rss_text),
                ("uptime", snapshot.uptime),
            ]
        )
        if not self._recommendations and snapshot.connected and not snapshot.model_ready:
            self.load_recommendations()
        if self._recommendations:
            self._render_recommendations()

    # ------------------------------------------------------------------ #
    def load_recommendations(self) -> None:
        payload = self.controller.download_recommendations()
        self._recommendations = list(payload.get("recommendations") or [])
        if not payload.get("downloads_enabled", True):
            self.download_info.setText(
                "Model downloads are disabled in the configuration (downloads.enabled = false)."
            )
        elif not self._recommendations:
            self.download_info.setText(
                "No catalogue model fits this machine's memory budget. Install a smaller model "
                "manually, or free up memory and rescan."
            )
        else:
            self.download_info.setText(
                f"Budget {payload.get('budget', '?')} · these fit and are verified after download."
            )
        self._render_recommendations()

    def _render_recommendations(self) -> None:
        while self.recommendations_layout.count():
            item = self.recommendations_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for model in self._recommendations[:4]:
            row = QWidget()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(10)
            label = QLabel(
                f"<b>{model.get('name')}</b><br>"
                f"<span style='color:{MUTED}'>{model.get('size')} · {model.get('parameters')} · "
                f"{model.get('quantization')} · {model.get('provider')}</span>"
            )
            label.setWordWrap(True)
            fits = bool(model.get("fits", True))
            tag = Pill("fits" if fits else "too large", "ok" if fits else "bad")
            download_button = button("Download…", "Ghost")
            download_button.setEnabled(fits)
            download_button.setToolTip(
                "LOKI shows the source and size first; nothing is downloaded until you confirm."
            )
            download_button.clicked.connect(lambda _=False, m=model: self._confirm_download(m))
            layout.addWidget(label, 1)
            layout.addWidget(tag)
            layout.addWidget(download_button)
            self.recommendations_layout.addWidget(row)

    # ------------------------------------------------------------------ #
    def _confirm_download(self, model: Dict[str, Any]) -> None:
        plan_payload = self.controller.download_plan(str(model.get("id")))
        plan = plan_payload.get("plan") or {}
        if not plan:
            QMessageBox.warning(
                self,
                "Cannot download this model",
                str(plan_payload.get("error") or "The engine refused this download."),
            )
            return
        text = (
            f"Download {plan.get('name')}?\n\n"
            f"Size:      {plan.get('size')}\n"
            f"Source:    {plan.get('source')}\n"
            f"Target:    {plan.get('destination')}\n"
            f"Checks:    {plan.get('verification')}\n\n"
            "LOKI verifies what it receives and will not activate the model unless a real "
            "inference test passes."
        )
        answer = QMessageBox.question(
            self,
            "Download model",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self.download_note.setText("Download cancelled — nothing was transferred.")
            return
        result = self.controller.start_download(str(model.get("id")), consent=True)
        job = result.get("download") or {}
        if not result.get("ok"):
            QMessageBox.warning(self, "Download failed to start", str(result.get("error") or ""))
            return
        self.download_progress.setVisible(True)
        self.download_progress.setValue(0)
        self.download_note.setText(f"Downloading {job.get('name') or model.get('name')}…")

    def _on_download_progress(self, payload: Dict[str, Any]) -> None:
        progress = payload.get("progress")
        if progress is not None:
            self.download_progress.setVisible(True)
            self.download_progress.setValue(int(float(progress) * 100))
        self.download_note.setText(
            f"{payload.get('phase', '')} · {payload.get('bytes_done_human', '')}"
            f" {('/ ' + str(payload.get('bytes_total_human'))) if payload.get('bytes_total_human') else ''}"
            f" {payload.get('speed_human') or ''}".strip()
        )

    def _on_download_finished(self, payload: Dict[str, Any]) -> None:
        status = payload.get("status")
        if status == "completed":
            self.download_progress.setValue(100)
            activation = payload.get("activation") or {}
            self.download_note.setText(
                "Downloaded and verified."
                + (f" Activated: {activation.get('model')}" if activation.get("ok") else
                   f" Activation: {activation.get('reason') or 'pending'}")
            )
            self.load_recommendations()
        else:
            self.download_progress.setVisible(False)
            self.download_note.setText(
                f"{status}: {payload.get('error') or ''} {payload.get('hint') or ''}".strip()
            )

    # ------------------------------------------------------------------ #
    def _profile_changed(self, profile: str) -> None:
        if profile:
            self.controller.update_settings({"operating_profile": profile})

    def _restart_ai(self) -> None:
        self.restart_ai.setEnabled(False)
        self.restart_ai.setText("Restarting…")
        result = self.controller.restart_ai()
        self.restart_ai.setEnabled(True)
        self.restart_ai.setText("Restart AI")
        if not result.get("ok"):
            QMessageBox.warning(
                self,
                "AI restart failed",
                f"{result.get('error') or result.get('reason') or 'unknown error'}\n\n"
                f"{result.get('hint') or ''}",
            )

    def _rescan(self) -> None:
        try:
            self.controller.discover(deep=True)
        except Exception as exc:  # noqa: BLE001 - reported inline
            self.download_note.setText(f"Rescan failed: {getattr(exc, 'message', exc)}")
            return
        self._recommendations = []
        self.load_recommendations()

    def _unload(self) -> None:
        if self.controller.client is None:
            return
        result = self.controller.client.unload_model()
        if not result.get("ok"):
            QMessageBox.information(
                self,
                "Model not unloaded",
                str((result.get("result") or {}).get("reason") or "The engine refused to unload it."),
            )

    def _selected(self, table: QTableWidget) -> Optional[int]:
        rows = table.selectionModel().selectedRows() if table.selectionModel() else []
        return rows[0].row() if rows else None

    def _toggle_provider(self) -> None:
        row = self._selected(self.providers_table)
        if row is None:
            return
        snapshot = self.controller.snapshot
        if row >= len(snapshot.providers):
            return
        provider = snapshot.providers[row]
        disabled = bool((provider.get("metadata") or {}).get("disabled"))
        result = self.controller.set_provider_enabled(str(provider.get("provider")), disabled)
        if not result.get("ok"):
            QMessageBox.warning(self, "Provider change refused", str(result.get("error") or ""))

    def _probe_provider(self) -> None:
        row = self._selected(self.providers_table)
        if row is None or self.controller.client is None:
            return
        snapshot = self.controller.snapshot
        if row >= len(snapshot.providers):
            return
        provider_id = str(snapshot.providers[row].get("provider"))
        result = self.controller.probe_provider(provider_id)
        if not result.get("ok"):
            QMessageBox.warning(
                self,
                "Probe failed",
                f"{provider_id}: {result.get('error') or 'the engine did not answer'}",
            )
            return
        status = (result.get("result") or {}).get("provider") or {}
        state = "running" if status.get("running") or status.get("reachable") else (
            "installed but stopped" if status.get("installed") else "not found"
        )
        detail = status.get("error") or status.get("endpoint") or ""
        QMessageBox.information(
            self,
            f"{provider_id}",
            f"{state}\n{detail}".strip(),
        )

    def _activate_model(self) -> None:
        row = self._selected(self.models_table)
        if row is None:
            return
        snapshot = self.controller.snapshot
        if row >= len(snapshot.models):
            return
        key = snapshot.models[row].get("key") or f"{snapshot.models[row].get('provider')}::{snapshot.models[row].get('id')}"
        result = self.controller.select_model(str(key))
        if not result.get("ok"):
            outcome = result.get("outcome") or {}
            QMessageBox.warning(
                self,
                "Model not activated",
                f"{outcome.get('reason') or result.get('error') or 'unknown error'}\n\n"
                f"{outcome.get('hint') or ''}",
            )


__all__ = ["AiSystemView"]
