import os
import json
import subprocess
import sys
import time
from dataclasses import dataclass

from PySide6.QtCore import QSettings, QThread, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QProgressBar,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


@dataclass
class ConversionProfile:
    name: str
    video_codec: str
    preset: str
    crf: int


PROFILES = [
    ConversionProfile(name="Schnell (x264, CRF 24)", video_codec="libx264", preset="fast", crf=24),
    ConversionProfile(name="Balance (x264, CRF 22)", video_codec="libx264", preset="medium", crf=22),
    ConversionProfile(name="Kompakt (x265, CRF 28)", video_codec="libx265", preset="medium", crf=28),
]

PROFILE_FAST = PROFILES[0]
PROFILE_BALANCED = PROFILES[1]
PROFILE_COMPACT = PROFILES[2]
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".mov", ".avi", ".m4v", ".webm"}
SETTINGS_ORG = "mkv2mp4"
SETTINGS_APP = "mkv2mp4"
SETTINGS_LAST_DIR_KEY = "ui/last_dir"


def _get_start_directory() -> str:
    settings = QSettings(SETTINGS_ORG, SETTINGS_APP)
    value = settings.value(SETTINGS_LAST_DIR_KEY, "")
    if isinstance(value, str) and os.path.isdir(value):
        return value

    home = os.path.expanduser("~")
    if os.path.isdir(home):
        return home
    return ""


def _remember_directory(path: str) -> None:
    directory = path if os.path.isdir(path) else os.path.dirname(path)
    if not directory or not os.path.isdir(directory):
        return

    settings = QSettings(SETTINGS_ORG, SETTINGS_APP)
    settings.setValue(SETTINGS_LAST_DIR_KEY, directory)


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    units = ["KB", "MB", "GB", "TB"]
    value = float(num_bytes)
    for unit in units:
        value /= 1024.0
        if value < 1024:
            return f"{value:.2f} {unit}"
    return f"{value:.2f} PB"


def ensure_ffmpeg_available() -> None:
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise RuntimeError(
            "FFmpeg wurde nicht gefunden. Bitte ffmpeg installieren und in den PATH aufnehmen."
        ) from exc


def probe_video_dimensions(input_file: str) -> tuple[int, int] | None:
    """Reads width and height of the first video stream via ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=s=x:p=0",
        input_file,
    ]
    process = subprocess.run(cmd, capture_output=True, text=True)
    if process.returncode != 0:
        return None

    line = process.stdout.strip()
    if "x" not in line:
        return None

    width_s, height_s = line.split("x", maxsplit=1)
    try:
        return int(width_s), int(height_s)
    except ValueError:
        return None


def _parse_fraction(value: str | None) -> float | None:
    if not value or value in {"0/0", "N/A"}:
        return None
    if "/" in value:
        left, right = value.split("/", maxsplit=1)
        try:
            denominator = float(right)
            if denominator == 0:
                return None
            return float(left) / denominator
        except ValueError:
            return None
    try:
        return float(value)
    except ValueError:
        return None


def _fmt_bitrate(bits_per_second: int | None) -> str:
    if not bits_per_second or bits_per_second <= 0:
        return "n/a"
    if bits_per_second >= 1_000_000:
        return f"{bits_per_second / 1_000_000:.2f} Mbit/s"
    if bits_per_second >= 1_000:
        return f"{bits_per_second / 1_000:.2f} kbit/s"
    return f"{bits_per_second} bit/s"


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "n/a"
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    return f"{minutes} min {rest:05.2f} s"


def probe_media_info(input_file: str) -> dict | None:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        input_file,
    ]
    process = subprocess.run(cmd, capture_output=True, text=True)
    if process.returncode != 0:
        return None

    try:
        return json.loads(process.stdout)
    except json.JSONDecodeError:
        return None


def format_media_info_text(input_file: str, info: dict) -> str:
    lines: list[str] = []
    filename = os.path.basename(input_file)
    file_size = os.path.getsize(input_file)
    lines.append(f"Datei: {filename}")
    lines.append(f"Pfad: {input_file}")
    lines.append(f"Dateigröße: {format_bytes(file_size)}")

    fmt = info.get("format", {})
    format_name = fmt.get("format_name", "n/a")
    format_long_name = fmt.get("format_long_name", "n/a")
    lines.append(f"Container: {format_name} ({format_long_name})")

    duration_s = None
    duration_raw = fmt.get("duration")
    if duration_raw:
        try:
            duration_s = float(duration_raw)
        except ValueError:
            duration_s = None
    lines.append(f"Dauer: {_fmt_duration(duration_s)}")

    total_bitrate = None
    bitrate_raw = fmt.get("bit_rate")
    if bitrate_raw:
        try:
            total_bitrate = int(bitrate_raw)
        except ValueError:
            total_bitrate = None
    lines.append(f"Gesamtbitrate: {_fmt_bitrate(total_bitrate)}")

    streams = info.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]

    lines.append("")
    lines.append(f"Streams: Video {len(video_streams)}, Audio {len(audio_streams)}, Untertitel {len(subtitle_streams)}")

    if video_streams:
        v = video_streams[0]
        width = v.get("width", "n/a")
        height = v.get("height", "n/a")
        codec = v.get("codec_name", "n/a")
        profile = v.get("profile", "n/a")
        pix_fmt = v.get("pix_fmt", "n/a")
        color_space = v.get("color_space", "n/a")
        color_range = v.get("color_range", "n/a")
        fps = _parse_fraction(v.get("avg_frame_rate"))
        lines.append("")
        lines.append("Video (Stream 0):")
        lines.append(f"  Auflösung: {width}x{height}")
        lines.append(f"  Codec: {codec}")
        lines.append(f"  Profil: {profile}")
        if fps is not None:
            lines.append(f"  Framerate: {fps:.3f} fps")
        else:
            lines.append("  Framerate: n/a")
        lines.append(f"  Pixel-Format: {pix_fmt}")
        lines.append(f"  Farbraum: {color_space}")
        lines.append(f"  Color Range: {color_range}")

        vbps = None
        v_bitrate_raw = v.get("bit_rate")
        if v_bitrate_raw:
            try:
                vbps = int(v_bitrate_raw)
            except ValueError:
                vbps = None
        lines.append(f"  Bitrate: {_fmt_bitrate(vbps)}")

    for idx, a in enumerate(audio_streams, start=1):
        codec = a.get("codec_name", "n/a")
        channels = a.get("channels", "n/a")
        sample_rate = a.get("sample_rate", "n/a")
        language = a.get("tags", {}).get("language", "n/a")

        abps = None
        a_bitrate_raw = a.get("bit_rate")
        if a_bitrate_raw:
            try:
                abps = int(a_bitrate_raw)
            except ValueError:
                abps = None

        lines.append("")
        lines.append(f"Audio {idx}:")
        lines.append(f"  Codec: {codec}")
        lines.append(f"  Sprache: {language}")
        lines.append(f"  Kanäle: {channels}")
        lines.append(f"  Sample Rate: {sample_rate} Hz")
        lines.append(f"  Bitrate: {_fmt_bitrate(abps)}")

    if subtitle_streams:
        lines.append("")
        lines.append("Untertitel:")
        for idx, s in enumerate(subtitle_streams, start=1):
            codec = s.get("codec_name", "n/a")
            language = s.get("tags", {}).get("language", "n/a")
            lines.append(f"  {idx}. Codec: {codec}, Sprache: {language}")

    return "\n".join(lines)


def recommend_profile_by_dimensions(width: int, height: int) -> ConversionProfile:
    """Simple default recommendation for TV usage by source resolution."""
    max_edge = max(width, height)
    if max_edge >= 3840:
        return PROFILE_BALANCED
    if max_edge >= 1920:
        return PROFILE_COMPACT
    return PROFILE_FAST

def tv_quality_hint(width: int, height: int, fps: float | None) -> str:
    """Returns a compact TV-oriented quality hint based on source complexity."""
    max_edge = max(width, height)
    high_fps = fps is not None and fps >= 50.0

    if max_edge >= 3840:
        if high_fps:
            return "4K mit hoher Bildrate: eher konservativ encodieren, sonst eher sichtbar bei Bewegung."
        return "4K: auf großen TVs werden Artefakte schneller sichtbar, moderates Profil empfohlen."
    if max_edge >= 1920:
        if high_fps:
            return "Full-HD mit hoher Bildrate: in schnellen Szenen auf ausreichend Bitrate achten."
        return "Full-HD: im Wohnzimmer meist robust, leichte Kompression oft unauffällig."
    return "Unter Full-HD: Kompression fällt am TV oft weniger auf, abhängig von Quelle und Sitzabstand."


def _estimate_profile_ratio(
    profile: ConversionProfile,
    width: int | None,
    height: int | None,
    fps: float | None,
    source_video_codec: str | None,
) -> float:
    # Heuristik: grobes Verhältnis Ausgabe/Input je Profil und Quellkomplexität.
    if profile.video_codec == "libx265":
        ratio = 0.58 if profile.crf >= 28 else 0.68
    else:
        ratio = 0.78 if profile.crf >= 24 else 0.90

    if width and height:
        max_edge = max(width, height)
        if max_edge >= 3840:
            ratio += 0.08
        elif max_edge <= 1280:
            ratio -= 0.06

    if fps is not None:
        if fps >= 50.0:
            ratio += 0.06
        elif fps <= 24.0:
            ratio -= 0.03

    if source_video_codec in {"hevc", "h265", "av1", "vp9"}:
        ratio += 0.10

    return max(0.35, min(1.20, ratio))


def estimate_compression_text(path: str) -> str | None:
    info = probe_media_info(path)
    if info is None:
        return None

    streams = info.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)

    width = None
    height = None
    fps = None
    source_video_codec = None
    if video_stream is not None:
        w = video_stream.get("width")
        h = video_stream.get("height")
        if isinstance(w, int) and isinstance(h, int):
            width, height = w, h
        fps = _parse_fraction(video_stream.get("avg_frame_rate"))
        codec_name = video_stream.get("codec_name")
        if isinstance(codec_name, str):
            source_video_codec = codec_name.lower()

    lines: list[str] = ["Ca.-Schätzung Komprimierung (je nach Inhalt):"]
    for profile in PROFILES:
        ratio = _estimate_profile_ratio(profile, width, height, fps, source_video_codec)
        rate = 1.0 / ratio
        saving_pct = (1.0 - ratio) * 100.0

        # Unsicherheit bewusst großzügig, da CRF stark inhaltsabhängig ist.
        spread = 10.0
        if fps is not None and fps >= 50.0:
            spread += 4.0
        if width and height and max(width, height) >= 3840:
            spread += 4.0

        low = max(-20.0, saving_pct - spread)
        high = min(95.0, saving_pct + spread)
        lines.append(
            f"  {profile.name}: ca. {saving_pct:.0f}% kleiner ({low:.0f}% bis {high:.0f}%), Rate ~{rate:.2f}:1"
        )

    return "\n".join(lines)


class ConversionWorker(QThread):
    progress = Signal(int, int)
    profile_started = Signal(int, int, str)
    profile_result = Signal(dict)
    finished_ok = Signal()
    failed = Signal(str)

    def __init__(self, input_file: str, output_dir: str) -> None:
        super().__init__()
        self.input_file = input_file
        self.output_dir = output_dir

    def run(self) -> None:
        try:
            ensure_ffmpeg_available()
            input_size = os.path.getsize(self.input_file)
            file_stem = os.path.splitext(os.path.basename(self.input_file))[0]

            for index, profile in enumerate(PROFILES, start=1):
                self.profile_started.emit(index, len(PROFILES), profile.name)
                output_name = f"{file_stem}__{index}_{profile.video_codec}_crf{profile.crf}.mp4"
                output_path = os.path.join(self.output_dir, output_name)

                cmd = [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.input_file,
                    "-c:v",
                    profile.video_codec,
                    "-preset",
                    profile.preset,
                    "-crf",
                    str(profile.crf),
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    output_path,
                ]

                start_time = time.perf_counter()
                process = subprocess.run(cmd, capture_output=True, text=True)
                duration_s = time.perf_counter() - start_time

                if process.returncode != 0:
                    error_text = process.stderr.strip() or "Unbekannter FFmpeg-Fehler"
                    self.failed.emit(
                        f"Profil '{profile.name}' fehlgeschlagen.\n\nFFmpeg: {error_text}"
                    )
                    return

                output_size = os.path.getsize(output_path)
                saved_bytes = input_size - output_size
                saved_pct = (saved_bytes / input_size * 100.0) if input_size > 0 else 0.0

                self.profile_result.emit(
                    {
                        "profil": profile.name,
                        "ausgabe": output_path,
                        "groesse_alt": input_size,
                        "groesse_neu": output_size,
                        "ersparnis_b": saved_bytes,
                        "ersparnis_pct": saved_pct,
                        "zeit_s": duration_s,
                    }
                )
                self.progress.emit(index, len(PROFILES))

            self.finished_ok.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class ExplorationTab(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.selected_file = ""
        self.worker: ConversionWorker | None = None
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.file_label = QLabel("Keine Eingabedatei ausgewählt")
        self.file_label.setWordWrap(True)
        layout.addWidget(self.file_label)

        self.recommendation_label = QLabel("Empfehlung: Noch keine Datei analysiert")
        self.recommendation_label.setWordWrap(True)
        layout.addWidget(self.recommendation_label)

        button_row = QHBoxLayout()
        self.pick_btn = QPushButton("Datei auswählen")
        self.pick_btn.clicked.connect(self.pick_file)
        button_row.addWidget(self.pick_btn)

        self.start_btn = QPushButton("Erkundung starten")
        self.start_btn.clicked.connect(self.start_exploration)
        self.start_btn.setEnabled(False)
        button_row.addWidget(self.start_btn)
        layout.addLayout(button_row)

        self.progress_label = QLabel("Bereit")
        layout.addWidget(self.progress_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, len(PROFILES))
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            [
                "Profil",
                "Dateigröße vorher",
                "Dateigröße nachher",
                "Ersparnis",
                "Ersparnis %",
                "Zeit (min)",
                "Ausgabe (.mp4)",
            ]
        )
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        layout.addWidget(self.table)

    def pick_file(self) -> None:
        start_dir = _get_start_directory()
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Quelldatei auswählen",
            start_dir,
            "Video-Dateien (*.mkv *.mp4 *.mov *.avi *.m4v *.webm);;Alle Dateien (*.*)",
        )
        if not path:
            return
        _remember_directory(path)
        self.selected_file = path
        self.file_label.setText(f"Eingabe: {path}")
        estimate_text = estimate_compression_text(path)
        dimensions = probe_video_dimensions(path)
        if dimensions is None:
            recommendation_text = (
                "Empfehlung: Konnte die Auflösung nicht erkennen. Standard: Balance (x264, CRF 22)."
            )
            if estimate_text:
                recommendation_text = f"{recommendation_text}\n{estimate_text}"
            self.recommendation_label.setText(recommendation_text)
        else:
            width, height = dimensions
            recommendation = recommend_profile_by_dimensions(width, height)
            recommendation_text = f"Empfehlung für {width}x{height}: {recommendation.name}"
            if estimate_text:
                recommendation_text = f"{recommendation_text}\n{estimate_text}"
            self.recommendation_label.setText(recommendation_text)
        self.start_btn.setEnabled(True)

    def start_exploration(self) -> None:
        if not self.selected_file:
            QMessageBox.warning(self, "Hinweis", "Bitte zuerst eine Datei auswählen.")
            return

        output_dir = os.path.join(os.path.dirname(self.selected_file), "_exploration_mp4")
        os.makedirs(output_dir, exist_ok=True)

        self.table.setRowCount(0)
        self.progress_bar.setValue(0)
        self.progress_label.setText("Konvertierung läuft...")
        self.start_btn.setEnabled(False)
        self.pick_btn.setEnabled(False)

        self.worker = ConversionWorker(self.selected_file, output_dir)
        self.worker.progress.connect(self.on_progress)
        self.worker.profile_started.connect(self.on_profile_started)
        self.worker.profile_result.connect(self.on_profile_result)
        self.worker.finished_ok.connect(self.on_done)
        self.worker.failed.connect(self.on_failed)
        self.worker.start()

    def on_profile_started(self, current: int, total: int, profile_name: str) -> None:
        self.progress_label.setText(f"Profil {current}/{total} läuft: {profile_name}")

    def on_progress(self, done: int, total: int) -> None:
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(done)
        self.progress_label.setText(f"Profil {done}/{total} abgeschlossen")

    def on_profile_result(self, result: dict) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)

        self.table.setItem(row, 0, QTableWidgetItem(result["profil"]))
        self.table.setItem(row, 1, QTableWidgetItem(format_bytes(result["groesse_alt"])))
        self.table.setItem(row, 2, QTableWidgetItem(format_bytes(result["groesse_neu"])))
        self.table.setItem(row, 3, QTableWidgetItem(format_bytes(result["ersparnis_b"])))
        self.table.setItem(row, 4, QTableWidgetItem(f"{result['ersparnis_pct']:.2f} %"))
        self.table.setItem(row, 5, QTableWidgetItem(f"{result['zeit_s'] / 60.0:.2f}"))
        self.table.setItem(row, 6, QTableWidgetItem(result["ausgabe"]))

    def on_done(self) -> None:
        self.progress_label.setText("Erkundung abgeschlossen")
        self.start_btn.setEnabled(True)
        self.pick_btn.setEnabled(True)

    def on_failed(self, message: str) -> None:
        self.progress_label.setText("Fehler bei der Erkundung")
        self.start_btn.setEnabled(True)
        self.pick_btn.setEnabled(True)
        QMessageBox.critical(self, "FFmpeg-Fehler", message)


class FolderTab(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.selected_folder = ""
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.folder_label = QLabel("Kein Ordner ausgewählt")
        self.folder_label.setWordWrap(True)
        layout.addWidget(self.folder_label)

        button_row = QHBoxLayout()
        self.pick_btn = QPushButton("Ordner auswählen")
        self.pick_btn.clicked.connect(self.pick_folder)
        button_row.addWidget(self.pick_btn)

        self.select_all_btn = QPushButton("Alle auswählen")
        self.select_all_btn.clicked.connect(lambda: self.set_all_checked(True))
        self.select_all_btn.setEnabled(False)
        button_row.addWidget(self.select_all_btn)

        self.deselect_all_btn = QPushButton("Alle abwählen")
        self.deselect_all_btn.clicked.connect(lambda: self.set_all_checked(False))
        self.deselect_all_btn.setEnabled(False)
        button_row.addWidget(self.deselect_all_btn)
        layout.addLayout(button_row)

        self.selection_info_label = QLabel("Keine Dateien geladen")
        layout.addWidget(self.selection_info_label)

        self.file_list = QListWidget()
        self.file_list.itemChanged.connect(self.update_selection_info)
        layout.addWidget(self.file_list)

    def pick_folder(self) -> None:
        start_dir = _get_start_directory()
        folder = QFileDialog.getExistingDirectory(self, "Ordner auswählen", start_dir)
        if not folder:
            return

        _remember_directory(folder)
        self.selected_folder = folder
        self.folder_label.setText(f"Ordner: {folder}")
        self.load_video_files()

    def load_video_files(self) -> None:
        self.file_list.blockSignals(True)
        self.file_list.clear()

        files = []
        for entry in os.listdir(self.selected_folder):
            full_path = os.path.join(self.selected_folder, entry)
            if not os.path.isfile(full_path):
                continue
            _, ext = os.path.splitext(entry)
            if ext.lower() in VIDEO_EXTENSIONS:
                files.append(entry)

        files.sort(key=str.lower)

        for filename in files:
            item = QListWidgetItem(filename)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.file_list.addItem(item)

        self.file_list.blockSignals(False)

        has_files = len(files) > 0
        self.select_all_btn.setEnabled(has_files)
        self.deselect_all_btn.setEnabled(has_files)

        if has_files:
            self.update_selection_info()
        else:
            self.selection_info_label.setText("Keine Videodateien im Ordner gefunden")

    def set_all_checked(self, checked: bool) -> None:
        if self.file_list.count() == 0:
            return

        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked

        self.file_list.blockSignals(True)
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            item.setCheckState(state)
        self.file_list.blockSignals(False)

        self.update_selection_info()

    def update_selection_info(self) -> None:
        total = self.file_list.count()
        selected = 0
        for i in range(total):
            if self.file_list.item(i).checkState() == Qt.CheckState.Checked:
                selected += 1

        self.selection_info_label.setText(f"Ausgewählt: {selected}/{total}")


class FileInfoTab(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.selected_file = ""
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.file_label = QLabel("Keine Datei ausgewählt")
        self.file_label.setWordWrap(True)
        layout.addWidget(self.file_label)

        button_row = QHBoxLayout()
        self.pick_btn = QPushButton("Datei auswählen")
        self.pick_btn.clicked.connect(self.pick_file)
        button_row.addWidget(self.pick_btn)
        layout.addLayout(button_row)

        self.info_text = QPlainTextEdit()
        self.info_text.setReadOnly(True)
        self.info_text.setPlainText("Datei auswählen, um Auflösung, Codecs und weitere Metadaten zu sehen.")
        layout.addWidget(self.info_text)

    def pick_file(self) -> None:
        start_dir = _get_start_directory()
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Videodatei auswählen",
            start_dir,
            "Video-Dateien (*.mkv *.mp4 *.mov *.avi *.m4v *.webm);;Alle Dateien (*.*)",
        )
        if not path:
            return

        _remember_directory(path)
        self.selected_file = path
        self.file_label.setText(f"Datei: {path}")

        info = probe_media_info(path)
        if info is None:
            self.info_text.setPlainText(
                "Metadaten konnten nicht gelesen werden. Bitte prüfen, ob ffprobe verfügbar ist und die Datei gültig ist."
            )
            return

        self.info_text.setPlainText(format_media_info_text(path, info))


class PlaceholderTab(QWidget):
    def __init__(self, title: str) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        label = QLabel(f"{title}-Ansicht folgt als nächster Schritt.")
        label.setWordWrap(True)
        layout.addWidget(label)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("mkv2mp4 - PySide6")
        self.resize(1050, 650)

        tabs = QTabWidget()
        tabs.addTab(FolderTab(), "Ordner")
        tabs.addTab(FileInfoTab(), "Datei")
        tabs.addTab(ExplorationTab(), "Erkundung")
        self.setCentralWidget(tabs)


def main() -> None:
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()