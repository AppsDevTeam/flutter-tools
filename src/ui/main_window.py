import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext, messagebox, simpledialog
import os
import threading
import queue

# ... (importy logiky) ...
from .ui_logger import UILogger
from .swipe_button import SwipeButton
from .project_selection import AddProjectDialog
from ..logic.nbsp_logic import run_add_nbsp_logic
from ..logic.serializable_logic import run_json_serializable_logic
from ..logic.build_logic import run_flutter_build_logic
from ..logic.build_session import BuildSession, PARAM_BUILD_SESSION
from ..logic.build_common import get_version_from_pubspec, calculate_bump, parse_env_file
from ..logic.web_deploy import read_deploy_stage, stage_config_path
from ..logic.build_web import WEB_RESOURCES_CDN_KEY, uses_resources_cdn
from ..logic.env_file import set_env_values
from .project_config_dialog import ConfigField, ProjectConfigDialog, RESULT_CANCEL, RESULT_SAVED
from .changelog_tickets_dialog import ChangelogTicketsDialog
from ..logic.release_notes import PARAM_REVIEW_TICKETS, REVIEW_CONTINUE
from ..logic.crash_reporting import (
    PROVIDER_FIREBASE, PROVIDER_GLITCHTIP, PROVIDER_NONE, PARAM_GLITCHTIP_TOKEN,
    read_provider, read_glitchtip_config, glitchtip_token_problem
)

# Výběr služby pro hlášení pádů (CRASH_REPORTING v adt_tools_config.env).
_PROVIDER_LABELS = {
    PROVIDER_FIREBASE: "Firebase Crashlytics",
    PROVIDER_GLITCHTIP: "GlitchTip",
    PROVIDER_NONE: "Žádné",
}
from ..config_manager import PRESET_DEFAULTS

from ..constants import (
    ADT_TOOLS_ENV_EXAMPLE, ADT_PROJECT_CONFIG_FILENAME, PRESET_MANUAL,
    KEY_TRANSLATIONS_PATH, KEY_PRESET, KEY_BUILD_TYPE, KEY_BUILD_MODE,
    KEY_FLAVOR, KEY_ENV, KEY_BUMP_STRATEGY, BUMP_NONE, BUMP_MAJOR, 
    BUMP_MINOR, BUMP_PATCH, BUMP_BUILD, KEY_GIT_PUSH, 
    KEY_DISABLE_OBFUSCATION, KEY_UPLOAD_SYMBOLS, KEY_INSTALL_COCOAPODS,
    KEY_CHECK_SQLITE_WEB, KEY_UPDATE_CHANGELOG, KEY_CHANGELOG_VIA_CLAUDE,
    KEY_WEB_ZIP, KEY_WEB_DEPLOY, KEY_UPLOAD_APP_STORE, KEY_APK_SHA256
)

class _SilentLogger:
    """Logger pro čtení konfigurace mimo build (bez výpisu do konzole)."""
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class MainWindow(tk.Toplevel):
    # Výchozí velikost; výška se pak přizpůsobí obsahu (_fit_window_to_content).
    _INITIAL_WIDTH = 800
    _INITIAL_HEIGHT = 750
    _CANCEL_TEXT = "Ukončit build"

    def __init__(self, parent, config_manager, current_project_name):
        super().__init__(parent) 
        self.protocol("WM_DELETE_WINDOW", parent.on_main_window_close)
        self.title(f"ADT flutter tools - {current_project_name}")
        # Výška se přizpůsobí obsahu (viz _fit_window_to_content), aby byl vidět log i Spustit build.
        self.geometry(f"{self._INITIAL_WIDTH}x{self._INITIAL_HEIGHT}")
        self.minsize(700, 450)

        self.config_manager = config_manager
        self.current_project_name = current_project_name
        
        self.is_running = False
        self.output_queue = queue.Queue()
        # Běžící build (přerušení swipe tlačítkem); None mimo build
        self._build_session = None
        self._build_cancel_state = None

        self._switch_to_project(current_project_name)

        self._is_loading_preset = False # Vlajka, která brání ukládání během načítání
        self._is_updating_ui = False

        # --- ZMĚNA: Oddělené proměnné ---
        self.build_vars = {} 
        self.preset_selector = None
        self.flavor_selector = None
        self.env_selector = None

        self.bump_strategy_map = {} # např. {"Povýšit major (2.0.0+6)": "major"}
        self.bump_dropdown = None # Reference na combobox
        
        # Samostatná proměnná pro NBSP, načtená z configu
        nbsp_settings = self.config_manager.get_project_nbsp_settings(current_project_name)
        self.translations_path = tk.StringVar(
            value=nbsp_settings.get(KEY_TRANSLATIONS_PATH, "assets/translations")
        )
        # Sledování změn pro NBSP
        self.translations_path.trace_add("write", self._save_nbsp_settings)

        # Osobní token pro GlitchTip: společný pro všechny projekty, jen v lokálním config.json.
        # Služba a cíl (CRASH_REPORTING, GLITCHTIP_*) jsou v adt_tools_config.env projektu (git).
        self.glitchtip_token = tk.StringVar(value=self.config_manager.get_glitchtip_token())
        self.glitchtip_token.trace_add(
            "write", lambda *args: self.config_manager.set_glitchtip_token(self.glitchtip_token.get().strip())
        )
        # Výsledek posledního čtení adt_tools_config.env pro vybraný flavor/env
        self._crash_provider = PROVIDER_FIREBASE
        self._glitchtip_missing = []

        # Nastavení projektu v adt_tools_config.env (git), ne v presetu: CanvasKit z vlastního serveru.
        self.web_own_resources = tk.BooleanVar(value=False)
        # --- KONEC ZMĚNY ---

        self._create_widgets()
        self._process_queue()
        
        # Načteme UI do stavu podle configu (až po vytvoření widgetů)
        self._load_last_preset()

        self._update_bump_dropdown_options()

    # ... (metody _switch_to_project, _ensure_project_config_exists, _create_widgets zůstávají stejné) ...
    def _switch_to_project(self, project_name):
        self.current_project_name = project_name
        self.config_manager.set_last_project(project_name)
        project_path = self.config_manager.get_project_path(project_name)
        
        if project_path and os.path.isdir(project_path):
            os.chdir(project_path)
            self.title(f"ADT flutter tools - {project_name}")
            print(f"--- Přepnuto do adresáře: {os.getcwd()} ---")
            self._ensure_project_config_exists()
        else:
            messagebox.showerror("Chyba cesty", f"Adresář pro projekt '{project_name}' nebyl nalezen:\n{project_path}")
            os.chdir(self.master.original_cwd) 
            self.title(f"ADT flutter tools - CHYBA PROJEKTU")

    def _ensure_project_config_exists(self):
        config_filename = ADT_PROJECT_CONFIG_FILENAME
        if not os.path.exists(config_filename):
            try:
                with open(config_filename, 'w', encoding='utf-8') as f:
                    f.write(ADT_TOOLS_ENV_EXAMPLE)
                print(f"--- Vytvořen nový konfigurační soubor: {config_filename} ---")
            except Exception as e:
                print(f"!!! Chyba při vytváření {config_filename}: {e} !!!")
                messagebox.showerror("Chyba souboru", f"Nepodařilo se vytvořit soubor {config_filename}:\n{e}")

    def _create_widgets(self):
        top_frame = ttk.Frame(self, padding=(10, 10, 10, 0))
        top_frame.pack(fill='x')
        ttk.Label(top_frame, text="Aktuální projekt:").pack(side='left')
        
        self.project_selector = ttk.Combobox(top_frame, state='readonly')
        self.project_selector.pack(side='left', expand=True, fill='x', padx=5)
        self.project_selector.bind("<<ComboboxSelected>>", self.on_project_switch)
        
        command = lambda: self.master.open_add_project_dialog(parent_window=self)
        ttk.Button(top_frame, text="+", width=3, command=command).pack(side='left')

        self.edit_btn = ttk.Button(top_frame, text="✎", width=3, command=self._show_project_options_menu)
        self.edit_btn.pack(side='left', padx=(5, 0))

        self.update_project_selector()
        
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(expand=True, fill="both", padx=10, pady=10)
        
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        
        # Vytvoříme build_vars PŘED vytvořením záložek
        self._initialize_build_vars()
        
        self.notebook.add(self._create_build_tab(), text="Build") 
        self.notebook.add(self._create_json_tab(), text="JsonSerializable")
        self.notebook.add(self._create_nbsp_tab(), text="Nezalomitelná mezera")

        self._define_console_tags(self.build_console)
        self._define_console_tags(self.json_console)
        self._define_console_tags(self.nbsp_console)

        try:
            last_tab_index = self.config_manager.get_last_tab()
            if 0 <= last_tab_index < len(self.notebook.tabs()):
                self.notebook.select(last_tab_index)
            else: self.notebook.select(0)
        except tk.TclError: pass 

    def _create_nbsp_tab(self):
        frame = ttk.Frame(self.notebook, padding="10")
        frame.grid_rowconfigure(1, weight=1, minsize=150)
        frame.grid_columnconfigure(0, weight=1)
        path_frame = ttk.Frame(frame)
        path_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        path_frame.grid_columnconfigure(1, weight=1)
        ttk.Label(path_frame, text="Cesta k překladům:").grid(row=0, column=0, padx=(0, 5))
        
        # --- ZMĚNA: Používá globální 'self.translations_path' ---
        self.path_entry = ttk.Entry(path_frame, textvariable=self.translations_path, state="readonly")
        
        self.path_entry.grid(row=0, column=1, sticky="ew")
        browse_button = ttk.Button(path_frame, text="Procházet...", command=self._browse_directory)
        browse_button.grid(row=0, column=2, padx=(5, 0))
        self.nbsp_console = scrolledtext.ScrolledText(frame, wrap=tk.WORD, height=10, state="disabled")
        self.nbsp_console.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        self.nbsp_run_button = ttk.Button(frame, text="Spustit", command=self._run_nbsp_script)
        self.nbsp_run_button.grid(row=2, column=0)
        return frame
        
    def _create_json_tab(self):
        # ... (metoda zůstává stejná) ...
        frame = ttk.Frame(self.notebook, padding="10")
        frame.grid_rowconfigure(0, weight=1, minsize=150)
        frame.grid_columnconfigure(0, weight=1)
        self.json_console = scrolledtext.ScrolledText(frame, wrap=tk.WORD, height=10, state="disabled")
        self.json_console.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
        self.json_run_button = ttk.Button(frame, text="Spustit", command=self._run_json_script)
        self.json_run_button.grid(row=1, column=0)
        return frame

    def _initialize_build_vars(self):
        """
        Inicializuje všechny Tkinter proměnné PRO ZÁLOŽKU BUILD.
        Hodnoty rovnou načítá z uloženého presetu 'Ručně', aby se nepřepsaly výchozími.
        """
        # 1. Načteme uložené hodnoty pro 'Ručně'
        presets = self.config_manager.get_project_build_presets(self.current_project_name)
        manual_settings = presets.get(PRESET_MANUAL, {})

        # 2. Inicializujeme proměnné s uloženými hodnotami (nebo defaulty, pokud nic není uloženo)
        self.build_vars = {
            KEY_PRESET: tk.StringVar(
                value=self.config_manager.get_last_build_preset_name(self.current_project_name)
            ),
            
            KEY_BUILD_TYPE: tk.StringVar(
                value=manual_settings.get(KEY_BUILD_TYPE, "apk")
            ),
            KEY_BUILD_MODE: tk.StringVar(
                value=manual_settings.get(KEY_BUILD_MODE, "release")
            ),
            KEY_FLAVOR: tk.StringVar(
                value=manual_settings.get(KEY_FLAVOR, "")
            ),
            KEY_ENV: tk.StringVar(
                value=manual_settings.get(KEY_ENV, "")
            ),
            KEY_BUMP_STRATEGY: tk.StringVar(
                value=manual_settings.get(KEY_BUMP_STRATEGY, BUMP_BUILD)
            ),
            
            KEY_GIT_PUSH: tk.BooleanVar(
                value=manual_settings.get(KEY_GIT_PUSH, True)
            ),
            KEY_DISABLE_OBFUSCATION: tk.BooleanVar(
                value=manual_settings.get(KEY_DISABLE_OBFUSCATION, False)
            ),
            KEY_UPLOAD_SYMBOLS: tk.BooleanVar(
                value=manual_settings.get(KEY_UPLOAD_SYMBOLS, True)
            ),
            KEY_INSTALL_COCOAPODS: tk.BooleanVar(
                value=manual_settings.get(KEY_INSTALL_COCOAPODS, True)
            ),
            KEY_UPLOAD_APP_STORE: tk.BooleanVar(
                value=manual_settings.get(KEY_UPLOAD_APP_STORE, PRESET_DEFAULTS[KEY_UPLOAD_APP_STORE])
            ),
            KEY_CHECK_SQLITE_WEB: tk.BooleanVar(
                value=manual_settings.get(KEY_CHECK_SQLITE_WEB, False)
            ),
            KEY_UPDATE_CHANGELOG: tk.BooleanVar(
                value=manual_settings.get(KEY_UPDATE_CHANGELOG, PRESET_DEFAULTS[KEY_UPDATE_CHANGELOG])
            ),
            KEY_CHANGELOG_VIA_CLAUDE: tk.BooleanVar(
                value=manual_settings.get(KEY_CHANGELOG_VIA_CLAUDE, PRESET_DEFAULTS[KEY_CHANGELOG_VIA_CLAUDE])
            ),
            KEY_WEB_ZIP: tk.BooleanVar(
                value=manual_settings.get(KEY_WEB_ZIP, PRESET_DEFAULTS[KEY_WEB_ZIP])
            ),
            KEY_WEB_DEPLOY: tk.BooleanVar(
                value=manual_settings.get(KEY_WEB_DEPLOY, PRESET_DEFAULTS[KEY_WEB_DEPLOY])
            ),
            KEY_APK_SHA256: tk.BooleanVar(
                value=manual_settings.get(KEY_APK_SHA256, PRESET_DEFAULTS[KEY_APK_SHA256])
            ),
        }
        
        # 3. Až teď zapneme sledování změn (trace)
        for key, var in self.build_vars.items():
            if key == KEY_PRESET:
                continue
            # Sledování strategie povýšení (ta se ukládá přes bind, ale pro jistotu ji necháme netracovanou nebo tracovanou,
            # zde raději netracujeme, protože dropdown má svůj bind)
            if key == KEY_BUMP_STRATEGY:
                continue
                
            var.trace_add("write", self._save_current_build_settings)

    def _create_checkbox(self, parent, text, var_key, **pack_kwargs):
        """
        Vytvoří Checkbutton, naváže ho na proměnnou a command, a zabalí ho.
        Vrací vytvořený widget (pro případnou další manipulaci).
        """
        check = ttk.Checkbutton(
            parent, 
            text=text, 
            variable=self.build_vars[var_key],
            command=self._save_current_build_settings
        )
        
        # Výchozí parametry pro pack, pokud nejsou přepsány v pack_kwargs
        pack_args = {"anchor": "w", "pady": 2}
        pack_args.update(pack_kwargs)
        
        check.pack(**pack_args)
        return check
        
    def _create_build_tab(self):
        frame = ttk.Frame(self.notebook, padding="10")
        frame.grid_columnconfigure(1, weight=1)
        
        # ... (preset, separator, build type, build mode, flavor, env) ...
        # (Řádky 0-5 zůstávají stejné)
        ttk.Label(frame, text="Rychlá volba:").grid(row=0, column=0, sticky="w", padx=5, pady=5)
        self.preset_selector = ttk.Combobox(
            frame, 
            textvariable=self.build_vars[KEY_PRESET], 
            state="readonly",
            postcommand=self._update_preset_list
        )
        self.preset_selector.grid(row=0, column=1, sticky="ew", padx=5, pady=5)
        self.preset_selector.bind("<<ComboboxSelected>>", self._on_preset_selected)
        
        preset_btn_frame = ttk.Frame(frame)
        preset_btn_frame.grid(row=0, column=2, sticky="w")
        ttk.Button(preset_btn_frame, text="+", width=3, command=self._add_preset).pack(side="left", padx=(0, 5))
        ttk.Button(preset_btn_frame, text="-", width=3, command=self._delete_preset).pack(side="left")
        ttk.Separator(frame, orient="horizontal").grid(row=1, column=0, columnspan=3, sticky="ew", pady=10)
        ttk.Label(frame, text="Typ buildu:").grid(row=2, column=0, sticky="w", padx=5, pady=2)
        build_type_combo = ttk.Combobox(
            frame, textvariable=self.build_vars[KEY_BUILD_TYPE],
            values=["apk", "appbundle", "ipa", "web", "macos", "linux", "windows"], state="readonly"
        )
        build_type_combo.grid(row=2, column=1, sticky="ew", padx=5, pady=2)
        ttk.Label(frame, text="Mód buildu:").grid(row=3, column=0, sticky="w", padx=5, pady=2)
        build_mode_combo = ttk.Combobox(
            frame, textvariable=self.build_vars[KEY_BUILD_MODE],
            values=["release", "profile", "debug"], state="readonly"
        )
        build_mode_combo.grid(row=3, column=1, sticky="ew", padx=5, pady=2)
        self.flavor_selector = self._create_dynamic_list_row(frame, 4, "Flavor:", "flavors", self.build_vars[KEY_FLAVOR])
        self.env_selector = self._create_dynamic_list_row(frame, 5, "Env:", "envs", self.build_vars[KEY_ENV])

        # --- ZMĚNA ROZLOŽENÍ ZDE (ŘÁDEK 6) ---
        # Frame pro Verzi a Checkboxy
        tasks_frame = ttk.Frame(frame)
        tasks_frame.grid(row=6, column=0, columnspan=3, sticky="ew", pady=5)
        tasks_frame.grid_columnconfigure(1, weight=1) # Necháme dropdown roztahovat

        # Řádek 0 (uvnitř tasks_frame): Verze
        ttk.Label(tasks_frame, text="Verze aplikace:").grid(row=0, column=0, sticky="nw", padx=5)
        self.bump_dropdown = ttk.Combobox(tasks_frame, state="readonly", width=30)
        self.bump_dropdown.grid(row=0, column=1, sticky="ew")
        self.bump_dropdown.bind("<<ComboboxSelected>>", self._on_bump_strategy_selected)
        
        checkbox_subframe = ttk.Frame(tasks_frame)
        checkbox_subframe.grid(row=1, column=0, columnspan=2, sticky="w", pady=(5,0), padx=5)

        self._create_checkbox(checkbox_subframe, "Nahrát na Git (Push)", KEY_GIT_PUSH)
        self._create_checkbox(checkbox_subframe, "Aktualizovat CHANGELOG.md", KEY_UPDATE_CHANGELOG)
        # Podvolba changelogu: Claude sepíše záznam podle .claude/commands/release-notes.md
        # v projektu; když selže, nástroj spadne na výpis git log jako dosud.
        self.changelog_claude_check = self._create_checkbox(
            checkbox_subframe,
            "Sepsat přes Claude (jinak výpis git log)",
            KEY_CHANGELOG_VIA_CLAUDE,
            padx=(20, 0)
        )
        self._create_checkbox(checkbox_subframe, "Instalovat Cocoapods (pro iOS)", KEY_INSTALL_COCOAPODS)
        # Místo otevření archivu v Xcode (Distribute App) nahraje IPA rovnou, jen u ipa buildu.
        self.app_store_check = self._create_checkbox(
            checkbox_subframe,
            "Nahrát do App Store Connect (účtem z Xcode)",
            KEY_UPLOAD_APP_STORE
        )
        self.apk_sha256_check = self._create_checkbox(
            checkbox_subframe,
            "Uložit SHA-256 k APK (.txt)",
            KEY_APK_SHA256
        )

        # ... (zbytek: obfuscate_frame, web_frame, konzole, tlačítko) ...
        # Všechny ostatní řádky se posunuly o 1 dolů
        obfuscate_frame = ttk.LabelFrame(frame, text="Obfuskace & Symboly", padding=5)
        obfuscate_frame.grid(row=7, column=0, columnspan=3, sticky="ew", padx=5, pady=5)

        # Služba pro hlášení pádů: zapisuje se do adt_tools_config.env (platí pro všechny, kdo projekt
        # buildí); kam se symboly nahrají, ukazuje popisek vedle.
        crash_row = ttk.Frame(obfuscate_frame)
        crash_row.pack(anchor="w", fill="x", pady=(0, 4))
        ttk.Label(crash_row, text="Hlášení pádů:").pack(side="left")
        self.crash_provider_combo = ttk.Combobox(
            crash_row, values=list(_PROVIDER_LABELS.values()), state="readonly", width=20
        )
        self.crash_provider_combo.pack(side="left", padx=(5, 5))
        self.crash_provider_combo.bind("<<ComboboxSelected>>", self._on_crash_provider_selected)
        self.glitchtip_settings_btn = ttk.Button(crash_row, text="Nastavit…", command=self._edit_glitchtip_config)
        self.crash_info_label = ttk.Label(obfuscate_frame, text="", justify="left")
        self.crash_info_label.pack(anchor="w", pady=(0, 4))

        self.obfuscate_check = self._create_checkbox(obfuscate_frame, "Vypnout obfuskaci", KEY_DISABLE_OBFUSCATION)
        self.obfuscate_check.pack(anchor="w")

        self.symbols_check = self._create_checkbox(
            obfuscate_frame, 
            # Text podle služby (CRASH_REPORTING), viz _update_crash_reporting_ui
            "Nahrát symboly", 
            KEY_UPLOAD_SYMBOLS, 
            padx=(20, 0)
        )

        # Token jen u GlitchTipu
        self.glitchtip_token_frame = ttk.Frame(obfuscate_frame)
        ttk.Label(self.glitchtip_token_frame, text="GlitchTip token:").pack(side="left")
        self.glitchtip_token_entry = ttk.Entry(self.glitchtip_token_frame, textvariable=self.glitchtip_token, show="•")
        self.glitchtip_token_entry.pack(side="left", fill="x", expand=True, padx=(5, 0))
        # Token je skrytý; zobrazit jde kvůli kontrole (např. že není vložený dvakrát).
        self.glitchtip_token_toggle = ttk.Button(
            self.glitchtip_token_frame, text="Zobrazit", width=8, command=self._toggle_glitchtip_token
        )
        self.glitchtip_token_toggle.pack(side="left", padx=(5, 0))
        # Kontrola formátu hned při psaní (např. token vložený dvakrát); platnost ověří build.
        self.glitchtip_token_hint = ttk.Label(obfuscate_frame, text="", foreground="#C62828")
        self.glitchtip_token.trace_add("write", lambda *args: self._update_glitchtip_token_hint())
        
        self.web_frame = ttk.LabelFrame(frame, text="Web", padding=5)
        self.web_frame.grid(row=8, column=0, columnspan=3, sticky="ew", padx=5, pady=5)
        self.web_check = self._create_checkbox(
            self.web_frame, 
            "Zkontrolovat sqlite3.wasm & sqflite_sw.js", 
            KEY_CHECK_SQLITE_WEB
        )
        ttk.Checkbutton(
            self.web_frame,
            text="CanvasKit z vlastního serveru (bez Google CDN)",
            variable=self.web_own_resources,
            command=self._on_web_resources_toggled
        ).pack(anchor="w", pady=(2, 0))
        ttk.Label(
            self.web_frame,
            text=f"Prohlížeč klienta pak nestahuje vykreslovací jádro od Googlu (GDPR, CSP). "
                 f"Nastavení projektu: {WEB_RESOURCES_CDN_KEY} v {ADT_PROJECT_CONFIG_FILENAME}.",
            foreground="#666666", wraplength=520, justify="left"
        ).pack(anchor="w", padx=(20, 0), pady=(0, 2))
        self._create_checkbox(self.web_frame, "Zabalit do ZIP (commitne se s buildem)", KEY_WEB_ZIP)
        # Text podle WEB_DEPLOY_STAGE, viz _update_web_deploy_ui
        self.web_deploy_check = self._create_checkbox(self.web_frame, "Nasadit na server", KEY_WEB_DEPLOY)
        
        # Log se při malém okně zmenší jako první (váha), tlačítko pod ním zůstane vidět.
        frame.grid_rowconfigure(9, weight=1, minsize=100)
        self.build_console = scrolledtext.ScrolledText(frame, wrap=tk.WORD, height=10, state="disabled")
        self.build_console.grid(row=9, column=0, columnspan=3, sticky="nsew", pady=(5, 10))
        
        self.build_run_button = ttk.Button(frame, text="Spustit build", command=self._run_build_script)
        self.build_run_button.grid(row=10, column=0, columnspan=3)
        # Během buildu nahradí tlačítko Spustit build (viz _set_ui_state)
        self.build_cancel_button = SwipeButton(frame, text=self._CANCEL_TEXT, command=self._cancel_build)
        self.build_cancel_button.grid(row=10, column=0, columnspan=3)
        self.build_cancel_button.grid_remove()

        # Navázání logiky (beze změny)
        self.build_vars[KEY_BUILD_TYPE].trace_add("write", self._update_build_ui_state)
        self.build_vars[KEY_DISABLE_OBFUSCATION].trace_add("write", self._update_build_ui_state)
        self.build_vars[KEY_UPDATE_CHANGELOG].trace_add("write", self._update_build_ui_state)
        self.build_vars[KEY_GIT_PUSH].trace_add("write", self._update_build_ui_state)
        self.build_vars[KEY_FLAVOR].trace_add("write", self._update_build_ui_state)
        self.build_vars[KEY_ENV].trace_add("write", self._update_build_ui_state)
        self._update_build_ui_state()
        self.build_vars[KEY_BUILD_TYPE].trace_add("write", lambda *args: self._update_build_ui_state())
        self.build_vars[KEY_DISABLE_OBFUSCATION].trace_add("write", lambda *args: self._update_build_ui_state())
        
        return frame
    
    def _update_bump_dropdown_options(self):
        """Načte aktuální verzi a dynamicky naplní dropdown pro povýšení verze."""
        if not self.bump_dropdown: # Pojistka, pokud se volá příliš brzy
            return
            
        # 1. Načteme aktuální verzi
        # Použijeme "falešný" logger, který jen sbírá chyby
        class VersionLogger:
            def __init__(self): self.error = None
            def info(self,t): pass
            def header(self,t): pass
            def success(self,t): pass
            def error(self,t): self.error = t
            def warn(self,t): pass
            def raw(self,t): pass
        
        v_logger = VersionLogger()
        _, v_name, b_num = get_version_from_pubspec(v_logger, log=False)
        
        if not v_name:
            self.bump_dropdown['values'] = ["Chyba čtení pubspec.yaml"]
            self.bump_dropdown.set("Chyba čtení pubspec.yaml")
            if v_logger.error:
                messagebox.showerror("Chyba verze", v_logger.error, parent=self)
            return
            
        # 2. Vypočítáme všechny možnosti
        strategies = {
            BUMP_NONE: "Nepovyšovat",
            BUMP_PATCH: "Povýšit patch",
            BUMP_BUILD: "Povýšit pouze build",
            BUMP_MINOR: "Povýšit minor",
            BUMP_MAJOR: "Povýšit major"
        }
        
        self.bump_strategy_map = {} # Mapování: "Popisek (1.2.4+6)" -> "patch"
        new_values = []
        
        for key, label in strategies.items():
            new_v, new_b = calculate_bump(v_name, b_num, key)
            full_string = f"{label}  ({new_v}+{new_b})"
            self.bump_strategy_map[full_string] = key
            new_values.append(full_string)

        # 3. Aktualizujeme dropdown
        self.bump_dropdown['values'] = new_values
        
        # 4. Nastavíme aktuálně vybranou hodnotu
        current_strategy_key = self.build_vars[KEY_BUMP_STRATEGY].get()
        current_value_string = None
        for k, v in self.bump_strategy_map.items():
            if v == current_strategy_key:
                current_value_string = k
                break
        
        if current_value_string:
            self.bump_dropdown.set(current_value_string)
        else:
            self.bump_dropdown.set(new_values[0]) # Fallback na "Nepovyšovat"
    
    def _on_bump_strategy_selected(self, event=None):
        """Zavolá se při výběru z dropdownu verzí."""
        selected_string = self.bump_dropdown.get()
        strategy_key = self.bump_strategy_map.get(selected_string, BUMP_NONE)
        self.build_vars[KEY_BUMP_STRATEGY].set(strategy_key)
        self._save_current_build_settings()

    # ... (metody _create_dynamic_list_row, _update_dynamic_list, _add_to_list_dialog, 
    # ... _remove_from_list, _update_build_ui_state zůstávají stejné) ...
    def _create_dynamic_list_row(self, parent, row, label, list_name, var):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=5, pady=2)
        
        combobox = ttk.Combobox(parent, textvariable=var, state="readonly")
        combobox.grid(row=row, column=1, sticky="ew", padx=5, pady=2)

        combobox.bind("<<ComboboxSelected>>", self._save_current_build_settings)
        
        btn_frame = ttk.Frame(parent)
        btn_frame.grid(row=row, column=2, sticky="w")
        
        ttk.Button(btn_frame, text="+", width=3, command=lambda: self._add_to_list_dialog(list_name, combobox)).pack(side="left", padx=(0, 5))
        ttk.Button(btn_frame, text="-", width=3, command=lambda: self._remove_from_list(list_name, combobox)).pack(side="left")
        
        self._update_dynamic_list(combobox, list_name)
        
        return combobox

    def _update_dynamic_list(self, combobox, list_name):
        items = self.config_manager.get_project_list(self.current_project_name, list_name)
        combobox['values'] = [""] + items
    
    def _add_to_list_dialog(self, list_name, combobox):
        new_item = simpledialog.askstring(f"Přidat {list_name}", f"Zadejte název nového {list_name}:", parent=self)
        if new_item and new_item.strip():
            items = self.config_manager.get_project_list(self.current_project_name, list_name)
            if new_item not in items:
                items.append(new_item)
                items.sort()
                self.config_manager.save_project_list(self.current_project_name, list_name, items)
                self._update_dynamic_list(combobox, list_name)
                combobox.set(new_item)

    def _remove_from_list(self, list_name, combobox):
        selected_item = combobox.get()
        if not selected_item:
            messagebox.showwarning("Chyba", "Není vybrána žádná položka ke smazání.", parent=self)
            return
        if messagebox.askyesno("Opravdu smazat?", f"Opravdu chcete smazat '{selected_item}' ze seznamu tohoto projektu?", parent=self):
            items = self.config_manager.get_project_list(self.current_project_name, list_name)
            if selected_item in items:
                items.remove(selected_item)
                self.config_manager.save_project_list(self.current_project_name, list_name, items)
                self._update_dynamic_list(combobox, list_name)
                combobox.set("")

    def _update_build_ui_state(self, *args):
        self._is_updating_ui = True
        
        try:
            build_type = self.build_vars[KEY_BUILD_TYPE].get()
            
            # Definice mobilních platforem, kde obfuskace dává smysl
            is_mobile = build_type in ['apk', 'appbundle', 'ipa']
            
            if is_mobile:
                # Povolíme checkbox obfuskace
                self.obfuscate_check.config(state="normal")
                
                # Logika pro symboly (závisí na tom, zda je obfuskace vypnutá)
                if self.build_vars[KEY_DISABLE_OBFUSCATION].get():
                    self.symbols_check.config(state="disabled")
                    self.build_vars[KEY_UPLOAD_SYMBOLS].set(False)
                else:
                    self.symbols_check.config(state="normal")
            elif build_type == 'web':
                # Web nemá obfuskaci (dart2js kód minifikuje sám); symboly = source mapy pro
                # GlitchTip (u Firebase se na webu nic nenahrává).
                self.obfuscate_check.config(state="disabled")
                self.symbols_check.config(state="normal")
            else:
                # Desktop: obfuskaci a symboly zakážeme
                self.obfuscate_check.config(state="disabled")
                self.symbols_check.config(state="disabled")
                # Volitelně můžeme nastavit vizuálně, že je to vypnuté, 
                # ale hodnotu v proměnné měnit nemusíme, logika to bude ignorovat.

            self._update_crash_reporting_ui(build_type)

            # Hodnota v presetu zůstává, logika ji mimo ipa build ignoruje.
            self.app_store_check.config(state="normal" if build_type == "ipa" else "disabled")
            self.apk_sha256_check.config(state="normal" if build_type == "apk" else "disabled")

            # Claude má smysl jen když se changelog vůbec aktualizuje
            if self.build_vars[KEY_UPDATE_CHANGELOG].get():
                self.changelog_claude_check.config(state="normal")
            else:
                self.changelog_claude_check.config(state="disabled")
                self.build_vars[KEY_CHANGELOG_VIA_CLAUDE].set(False)

            # Logika pro Web
            if build_type == "web":
                self.web_frame.grid() 
                self._update_web_deploy_ui()
                self.web_own_resources.set(not uses_resources_cdn(parse_env_file(_SilentLogger())))
            else:
                self.web_frame.grid_remove() 
                self.build_vars[KEY_CHECK_SQLITE_WEB].set(False)
                
        except (AttributeError, tk.TclError):
            pass
        finally:
            self._is_updating_ui = False # Vypneme ochranu

        # Rámeček Web a jiné volby přidávají řádky: okno se zvětší, aby log a tlačítko nezmizely.
        self.after_idle(self._fit_window_to_content)

    def _update_web_deploy_ui(self):
        """
        Nasazení podle WEB_DEPLOY_STAGE v adt_tools_config.env pro zvolený flavor / env: bez stage
        se nenabízí, bez pushu nemá smysl (server bere build z gitu).
        """
        flavor = self.build_vars[KEY_FLAVOR].get()
        env = self.build_vars[KEY_ENV].get()
        stage = read_deploy_stage(flavor, env, parse_env_file(_SilentLogger()))
        if not stage:
            # Bez stage pro tenhle flavor / env se nenasazuje: volba se odškrtne a nejde zapnout.
            target = " / ".join(part for part in (flavor, env) if part)
            missing = f"WEB_DEPLOY_STAGE pro {target}" if target else "WEB_DEPLOY_STAGE"
            self.web_deploy_check.config(
                text=f"Nasadit na server (v {ADT_PROJECT_CONFIG_FILENAME} chybí {missing})",
                state="disabled"
            )
            self.build_vars[KEY_WEB_DEPLOY].set(False)
            return

        self.web_deploy_check.config(text=f"Nasadit na server: make dep -- {stage} ({stage_config_path(stage)})")
        if self.build_vars[KEY_GIT_PUSH].get():
            self.web_deploy_check.config(state="normal")
        else:
            self.web_deploy_check.config(state="disabled")
            self.build_vars[KEY_WEB_DEPLOY].set(False)

    def _update_crash_reporting_ui(self, build_type):
        """
        Načte službu pro hlášení pádů z adt_tools_config.env (sdílené v gitu) pro vybraný
        flavor/env a ukáže ji: výběr služby, kam se symboly nahrají, popisek checkboxu, token.
        """
        flavor = self.build_vars[KEY_FLAVOR].get()
        env = self.build_vars[KEY_ENV].get()
        env_vars = parse_env_file(_SilentLogger())
        provider, unknown = read_provider(flavor, env, env_vars)
        self._crash_provider = provider
        self._glitchtip_missing = []

        # Službu jde přepnout jen pro celý projekt; s hodnotou pro flavor/env (CRASH_REPORTING_<…>)
        # by zápis obecné hodnoty nic nezměnil, proto výběr jen ukazuje.
        overridden = any(key.startswith("CRASH_REPORTING_") for key in env_vars)
        self.crash_provider_combo.set(_PROVIDER_LABELS[provider])
        self.crash_provider_combo.config(state="disabled" if overridden else "readonly")

        if provider == PROVIDER_GLITCHTIP:
            values, self._glitchtip_missing = read_glitchtip_config(flavor, env, env_vars)
            if self._glitchtip_missing:
                info = f"Chybí {', '.join(self._glitchtip_missing)}, doplňte přes Nastavit…"
            else:
                host = values["GLITCHTIP_URL"].split("://", 1)[-1].rstrip("/")
                info = f"Symboly do {host} / {values['GLITCHTIP_ORG']} / {values['GLITCHTIP_PROJECT']}"
            symbols_text = "Nahrát source mapy do GlitchTipu" if build_type == "web" else "Nahrát symboly do GlitchTipu"
            self.glitchtip_settings_btn.pack(side="left")
        elif provider == PROVIDER_NONE:
            info = "Projekt nemá hlášení pádů, symboly se nenahrávají"
            symbols_text = "Nahrát symboly (projekt nemá hlášení pádů)"
            self.glitchtip_settings_btn.pack_forget()
        else:
            info = "Symboly do Firebase Crashlytics"
            if unknown:
                info += f" (neznámá hodnota CRASH_REPORTING='{unknown}')"
            symbols_text = "Nahrát symboly do Firebase Crashlytics"
            if build_type == "web":
                symbols_text += " (na webu nic)"
            self.glitchtip_settings_btn.pack_forget()

        if overridden:
            info += " — služba nastavená pro flavor/env v souboru"
        self.crash_info_label.config(text=f"{info} ({ADT_PROJECT_CONFIG_FILENAME})")
        self.symbols_check.config(text=symbols_text)

        # Bez služby (nebo Firebase na webu) není co nahrát; hodnotu v presetu neměníme.
        if provider == PROVIDER_NONE or (provider == PROVIDER_FIREBASE and build_type == "web"):
            self.symbols_check.config(state="disabled")

        if provider == PROVIDER_GLITCHTIP:
            self.glitchtip_token_frame.pack(anchor="w", fill="x", padx=(20, 0), pady=(4, 0), after=self.symbols_check)
            self._update_glitchtip_token_hint()
        else:
            self.glitchtip_token_frame.pack_forget()
            self.glitchtip_token_hint.pack_forget()

    def _on_crash_provider_selected(self, event=None):
        """Zapíše službu do adt_tools_config.env; u GlitchTipu bez nastavení rovnou otevře dialog."""
        label = self.crash_provider_combo.get()
        provider = next(key for key, value in _PROVIDER_LABELS.items() if value == label)
        set_env_values({"CRASH_REPORTING": provider})
        self._update_build_ui_state()

        if provider == PROVIDER_GLITCHTIP and self._glitchtip_missing:
            self._edit_glitchtip_config()

    def _edit_glitchtip_config(self):
        """Dialog pro adresu, organizaci a projekt GlitchTipu (adt_tools_config.env)."""
        self._ask_glitchtip_config(
            intro="Kam se mají nahrávat symboly a source mapy. Token je osobní a zadává se zvlášť "
                  "v poli GlitchTip token, do souboru projektu nepatří.",
            skip_label=None,
        )

    def _ask_glitchtip_config(self, intro, skip_label):
        """RESULT_* z dialogu; uložené hodnoty zapíše a obnoví UI."""
        values, _ = read_glitchtip_config(
            self.build_vars[KEY_FLAVOR].get(), self.build_vars[KEY_ENV].get(), parse_env_file(_SilentLogger())
        )
        result, new_values = ProjectConfigDialog.ask(
            self,
            title="GlitchTip",
            intro=intro,
            fields=[
                ConfigField(
                    "GLITCHTIP_URL", "Adresa GlitchTipu",
                    "Adresa, na které GlitchTip běží (bez cesty).",
                    value=values["GLITCHTIP_URL"], placeholder="https://glitchtip.appsdevteam.com",
                ),
                ConfigField(
                    "GLITCHTIP_ORG", "Organizace",
                    "Zkratka organizace z adresy v GlitchTipu: …/<organizace>/projects/…",
                    value=values["GLITCHTIP_ORG"], placeholder="apps-dev-team",
                ),
                ConfigField(
                    "GLITCHTIP_PROJECT", "Projekt",
                    "Zkratka projektu z jeho nastavení v GlitchTipu (Settings → Projects).",
                    value=values["GLITCHTIP_PROJECT"], placeholder="longview",
                ),
            ],
            save_label="Uložit a pokračovat" if skip_label else "Uložit",
            skip_label=skip_label,
        )
        if result == RESULT_SAVED:
            set_env_values(new_values)
            self._update_build_ui_state()
        return result

    def _review_changelog_tickets(self, problems):
        """
        Volá build ze svého vlákna (PARAM_REVIEW_TICKETS): dialog ukáže v hlavním vlákně
        Tk a počká na odpověď. Vrací (REVIEW_*, {id Trello karty: klíč Jira}).
        """
        done = threading.Event()
        answer = {}

        def show():
            try:
                answer["value"] = ChangelogTicketsDialog.ask(self, problems)
            finally:
                done.set()

        self.after(0, show)
        done.wait()
        return answer.get("value", (REVIEW_CONTINUE, {}))

    def _fit_window_to_content(self):
        """
        Zvětší okno na výšku, kterou obsah potřebuje (nejvýš na výšku obrazovky); nikdy ho nezmenší,
        aby se nepřepisovala velikost, kterou si uživatel nastavil.
        """
        try:
            self.update_idletasks()
            # Než se okno zobrazí, Tk hlásí velikost 1x1: platí výchozí.
            mapped = self.winfo_ismapped()
            width = self.winfo_width() if mapped else self._INITIAL_WIDTH
            current = self.winfo_height() if mapped else self._INITIAL_HEIGHT
            required = self.winfo_reqheight()
            available = self.winfo_screenheight() - 100  # lišta menu a dock
            if current < required:
                self.geometry(f"{width}x{min(required, available)}")
        except tk.TclError:
            pass

    def _update_glitchtip_token_hint(self):
        problem = glitchtip_token_problem(self.glitchtip_token.get())
        if problem and self.glitchtip_token_frame.winfo_manager():
            self.glitchtip_token_hint.config(text=f"⚠ {problem}")
            self.glitchtip_token_hint.pack(anchor="w", padx=(20, 0), after=self.glitchtip_token_frame)
        else:
            self.glitchtip_token_hint.pack_forget()

    def _toggle_glitchtip_token(self):
        hidden = self.glitchtip_token_entry.cget("show") != ""
        self.glitchtip_token_entry.config(show="" if hidden else "•")
        self.glitchtip_token_toggle.config(text="Skrýt" if hidden else "Zobrazit")

    def _on_web_resources_toggled(self):
        """CanvasKit z vlastního serveru: WEB_RESOURCES_CDN=false, vypnutí vrátí výchozí CDN."""
        set_env_values({WEB_RESOURCES_CDN_KEY: "false" if self.web_own_resources.get() else None})

    def _show_project_options_menu(self):
        """Zobrazí kontextové menu pro úpravu aktuálního projektu."""
        menu = tk.Menu(self, tearoff=0)
        
        # Lambda funkce pro volání metod v App s názvem aktuálního projektu
        rename_cmd = lambda: self.master.on_rename_project(self.current_project_name)
        path_cmd = lambda: self.master.on_edit_project_path(self.current_project_name)
        delete_cmd = lambda: self.master.on_delete_project(self.current_project_name)
        
        menu.add_command(label="Přejmenovat projekt", command=rename_cmd)
        menu.add_command(label="Změnit cestu", command=path_cmd)
        menu.add_separator()
        menu.add_command(label="Smazat projekt", command=delete_cmd, foreground="red") # foreground funguje jen na některých OS
        
        # Zobrazení menu pod tlačítkem
        try:
            x = self.edit_btn.winfo_rootx()
            y = self.edit_btn.winfo_rooty() + self.edit_btn.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
            
    # --- METODY PRO PRESETY (upravené) ---
    
    def _gather_build_settings(self):
        """Shromáždí všechna nastavení POUZE z build_vars do slovníku."""
        settings = {}
        for key, var in self.build_vars.items():
            if key == KEY_PRESET: continue 
            settings[key] = var.get()
        return settings

    def _load_build_settings(self, settings):
        """Nastaví všechny prvky UI (POUZE build_vars) podle slovníku nastavení."""
        if not settings:
            settings = {}
        
        default_settings = self.config_manager.get_project_build_presets(self.current_project_name).get(PRESET_MANUAL, {})
            
        print("--- DEBUG: Aplikuji nastavení do UI ---")
        for key, var in self.build_vars.items():
            if key == KEY_PRESET: continue
            
            # 1. Hodnota z presetu
            val_from_preset = settings.get(key)
            # 2. Hodnota z Ručně (fallback)
            val_from_manual = default_settings.get(key)
            # 3. Aktuální hodnota (poslední záchrana)
            val_current = var.get()

            final_value = val_from_preset
            
            if final_value is None:
                print(f"   ! Klíč '{key}' chybí v presetu. Používám fallback (Ručně): {val_from_manual}")
                final_value = val_from_manual
                if final_value is None:
                    final_value = val_current
            else:
                print(f"   OK Klíč '{key}': {final_value}")

            var.set(final_value)

    def _save_current_build_settings(self, *args):
        """Uloží aktuální stav UI (POUZE build_vars) do aktivního presetu."""

        if self._is_loading_preset or self._is_updating_ui:
            return
        
        if not self.preset_selector: return 
        
        current_preset = self.build_vars[KEY_PRESET].get()
        current_settings = self._gather_build_settings()
        
        self.config_manager.save_project_build_preset(
            self.current_project_name, 
            current_preset, 
            current_settings
        )

    def _load_last_preset(self):
        """Načte poslední použitý build preset pro tento projekt."""
        preset_name = self.config_manager.get_last_build_preset_name(self.current_project_name)
        all_presets = self.config_manager.get_project_build_presets(self.current_project_name)
        
        if preset_name not in all_presets:
            preset_name = PRESET_MANUAL
            
        self.build_vars[KEY_PRESET].set(preset_name)
        self._on_preset_selected()

    def _on_preset_selected(self, *args):
        """Načte nastavení z vybraného build presetu."""
        selected_name = self.build_vars[KEY_PRESET].get()
        print(f"\n--- DEBUG: Vybírám preset: '{selected_name}' ---")
        
        all_presets = self.config_manager.get_project_build_presets(self.current_project_name)
        print(f"--- DEBUG: Dostupné presety v DB: {list(all_presets.keys())}")
        
        # 1. Zkusíme přímý přístup
        settings = all_presets.get(selected_name)
        
        if settings is not None:
            print("--- DEBUG: Nalezeno přesnou shodou.")
        
        # 2. Pokud nenalezeno, hledáme fuzzy shodu (kvůli mezerám)
        if settings is None:
            print("--- DEBUG: Nenalezeno přesně, zkouším fuzzy (strip)...")
            real_key = None
            for key in all_presets.keys():
                if key.strip() == selected_name.strip():
                    real_key = key
                    break
            
            if real_key:
                print(f"--- DEBUG: Nalezen klíč: '{real_key}'")
                settings = all_presets[real_key]
                selected_name = real_key 
            else:
                print("--- DEBUG: Nenalezeno ani fuzzy. Vracím prázdný slovník (bude použit fallback).")
                settings = {}

        print(f"--- DEBUG: Načtená data pro nastavení: {settings}")

        self._is_loading_preset = True
        self._load_build_settings(settings)
        self._update_bump_dropdown_options()
        self._is_loading_preset = False
        
        self.config_manager.save_last_build_preset_name(self.current_project_name, selected_name)

    def _update_preset_list(self):
        """
        Aktualizuje seznam v dropdownu presetů.
        Zajistí, že 'Ručně' je vždy první a zbytek je abecedně.
        """
        presets_dict = self.config_manager.get_project_build_presets(self.current_project_name)
        
        # Získáme všechny klíče
        all_keys = list(presets_dict.keys())
        
        # 1. Vyfiltrujeme vše kromě "Ručně" a seřadíme abecedně
        other_presets = sorted([k for k in all_keys if k != PRESET_MANUAL])
        
        # 2. Sestavíme finální seznam: ["Ručně"] + [zbytek]
        # Tím máme 100% jistotu, že "Ručně" je tam právě jednou a na začátku
        final_presets = [PRESET_MANUAL] + other_presets
        
        # 3. Nastavíme hodnoty do dropdownu
        if self.preset_selector:
            self.preset_selector['values'] = final_presets
            
            current_val = self.preset_selector.get()
            
            # --- OPRAVA ZDE ---
            # Pokud se aktuální hodnota přesně neshoduje (třeba kvůli mezeře),
            # zkusíme ji najít ve 'stripped' verzi, než to vzdáme.
            if current_val not in final_presets:
                # Zkusíme najít verzi s mezerou/bez mezery
                found = False
                for p in final_presets:
                    if p.strip() == current_val.strip():
                        self.preset_selector.set(p) # Nastavíme tu správnou verzi ze seznamu
                        # A pro jistotu aktualizujeme i last selected v configu
                        self.config_manager.save_last_build_preset_name(self.current_project_name, p)
                        found = True
                        break
                
                if not found:
                    self.preset_selector.set(PRESET_MANUAL)
        
    def _add_preset(self):
        """Uloží aktuální nastavení jako nový preset."""
        preset_name = simpledialog.askstring("Nový preset", "Zadejte název nového presetu:", parent=self)
        
        if preset_name:
            preset_name = preset_name.strip()
            
        if not preset_name or preset_name == PRESET_MANUAL:
            return
            
        current_settings = self._gather_build_settings()
        self.config_manager.save_project_build_preset(
            self.current_project_name,
            preset_name, 
            current_settings
        )
        
        self._update_preset_list()
        self.build_vars[KEY_PRESET].set(preset_name)

    def _delete_preset(self):
        """Smaže vybraný preset."""
        preset_name = self.build_vars[KEY_PRESET].get()
        if preset_name == PRESET_MANUAL:
            messagebox.showwarning("Chyba", "Nelze smazat základní preset 'Ručně'.", parent=self)
            return
        
        if messagebox.askyesno("Opravdu smazat?", f"Opravdu chcete smazat preset '{preset_name}'?", parent=self):
            self.config_manager.delete_project_build_preset(self.current_project_name, preset_name)
            self._update_preset_list()
            self.build_vars[KEY_PRESET].set(PRESET_MANUAL) 
            self._on_preset_selected()

    # --- NOVÁ METODA PRO UKLÁDÁNÍ NBSP ---
    def _save_nbsp_settings(self, *args):
        """Uloží aktuální stav UI záložky NBSP."""
        settings = {
            "translations_path": self.translations_path.get()
        }
        self.config_manager.save_project_nbsp_settings(self.current_project_name, settings)

    # --- Metody pro spouštění skriptů (zjednodušené) ---

    def _run_nbsp_script(self):
        """Spustí skript pro nezalomitelné mezery."""
        # Ukládání se děje automaticky přes trace
        path = self.translations_path.get()
        self._run_script_in_thread(lambda cb: run_add_nbsp_logic(path, cb), self.nbsp_console)

    def _run_json_script(self):
        """Spustí skript pro JsonSerializable."""
        self._run_script_in_thread(run_json_serializable_logic, self.json_console)

    def _run_build_script(self):
        """Spustí build s aktuálním nastavením UI."""
        # Ukládání se děje automaticky přes trace
        # Konfigurace projektu se mohla mezitím změnit (git pull, ruční úprava)
        self._update_build_ui_state()
        if (self._crash_provider == PROVIDER_GLITCHTIP and self._glitchtip_missing
                and str(self.symbols_check.cget("state")) != "disabled"
                and self.build_vars[KEY_UPLOAD_SYMBOLS].get()):
            result = self._ask_glitchtip_config(
                intro=f"Projekt hlásí pády do GlitchTipu, ale v {ADT_PROJECT_CONFIG_FILENAME} chybí "
                      f"{', '.join(self._glitchtip_missing)}. Bez nich se symboly nenahrají.",
                skip_label="Pokračovat bez nahrání symbolů",
            )
            if result == RESULT_CANCEL:
                return

        params = self._gather_build_settings()
        params[PARAM_GLITCHTIP_TOKEN] = self.glitchtip_token.get().strip()
        self._build_session = BuildSession()
        params[PARAM_BUILD_SESSION] = self._build_session
        params[PARAM_REVIEW_TICKETS] = self._review_changelog_tickets
        self._run_script_in_thread(
            run_flutter_build_logic, 
            self.build_console, 
            params,
            on_complete=self._update_bump_dropdown_options
        )

    # ... (metody on_project_switch, _on_tab_changed, update_project_selector, _set_ui_state,
    # ... _browse_directory, _clear_console, _run_script_in_thread, _process_queue
    # ...  zůstávají beze změny) ...
    def on_project_switch(self, event=None):
        new_project = self.project_selector.get()
        if new_project and new_project != self.current_project_name:
            self.master.show_main_app(new_project)

    def _on_tab_changed(self, event):
        try:
            index = self.notebook.index(self.notebook.select())
            self.config_manager.set_last_tab(index)
        except tk.TclError:
            pass 

    def update_project_selector(self):
        projects = list(self.config_manager.get_projects().keys())
        self.project_selector['values'] = projects
        self.project_selector.set(self.current_project_name)

    def _set_ui_state(self, is_running):
        self.is_running = is_running
        state = "disabled" if is_running else "normal"
        self.nbsp_run_button.config(state=state)
        self.json_run_button.config(state=state)
        self.build_run_button.config(state=state)
        self.project_selector.config(state=state)
        self.preset_selector.config(state=state)

        if is_running and self._build_session:
            self.build_run_button.grid_remove()
            self.build_cancel_button.reset(self._CANCEL_TEXT)
            self._build_cancel_state = None
            self.build_cancel_button.grid()
        elif not is_running:
            self._build_session = None
            self.build_cancel_button.grid_remove()
            self.build_run_button.grid()

    def _cancel_build(self):
        """Swipe dotažený do konce: přeruší build, ten pak vrátí změny."""
        session = self._build_session
        if session and session.cancel():
            self._refresh_build_cancel_button()
        else:
            self._refresh_build_cancel_button(force=True)

    def _refresh_build_cancel_button(self, force=False):
        """Stav swipe tlačítka podle běžícího buildu (volá se i z _process_queue)."""
        session = self._build_session
        if not session:
            return
        if session.irreversible:
            new_state = "locked"
        elif session.cancel_requested:
            new_state = "busy"
        else:
            new_state = "ready"
        if new_state == self._build_cancel_state and not force:
            return
        self._build_cancel_state = new_state
        if new_state == "locked":
            self.build_cancel_button.set_locked("Už nejde přerušit")
        elif new_state == "busy":
            self.build_cancel_button.set_busy("Přerušuji…")
        else:
            self.build_cancel_button.reset(self._CANCEL_TEXT)

    def _browse_directory(self):
        # --- ZMĚNA: Ukládá do 'self.translations_path' ---
        path = filedialog.askdirectory(initialdir=os.getcwd(), title="Vyberte složku s překlady")
        if path:
            try:
                rel_path = os.path.relpath(path, os.getcwd())
                self.translations_path.set(rel_path)
            except ValueError:
                self.translations_path.set(path)

    def _clear_console(self, console):
        console.config(state="normal")
        console.delete(1.0, tk.END)
        console.config(state="disabled")

    def _define_console_tags(self, console_widget):
        """Definuje barevné 'značky' (tags) pro daný textový widget."""
        console_widget.tag_configure("header", foreground="#00C853", font=("TkDefaultFont", 9, "bold")) # Zelená tučná
        console_widget.tag_configure("success", foreground="#00C853") # Zelená
        console_widget.tag_configure("error", foreground="#D50000", font=("TkDefaultFont", 9, "bold")) # Červená tučná
        console_widget.tag_configure("warn", foreground="#FFAB00") # Oranžová/Žlutá

    def _run_script_in_thread(self, logic_function, console_widget, params=None, on_complete=None):
        """Spustí logiku v odděleném vlákně a předá jí UILogger."""
        self._clear_console(console_widget)
        self._set_ui_state(True)
        
        def task():
            # --- ZMĚNA: Vytvoříme logger místo lambdy ---
            logger = UILogger(self.output_queue, console_widget)
            
            try:
                if params:
                    # Předáme logger do logické funkce
                    logic_function(params, logger)
                else:
                    # Předáme logger do logické funkce
                    logic_function(logger)
            except Exception as e:
                # Použijeme logger pro výpis chyby
                logger.error(f"Nastala neočekávaná chyba: {e}\n")
            finally:
                # Signál o konci posíláme stále stejným způsobem
                self.output_queue.put((None, None, None)) # Přidáno None pro tag

                if on_complete:
                    self.after(0, on_complete)
        
        threading.Thread(target=task, daemon=True).start()

    def _process_queue(self):
        """Zpracovává zprávy z fronty a aktualizuje UI."""
        try:
            while True:
                line, tag, console_widget = self.output_queue.get_nowait()
                
                if line is None:
                    self._set_ui_state(False)
                else:
                    console_widget.config(state="normal")
                    
                    if tag and tag != "info":
                        console_widget.insert(tk.END, line, tag)
                    else:
                        console_widget.insert(tk.END, line) # Bez tagu
                        
                    console_widget.see(tk.END)
                    console_widget.config(state="disabled")
        except queue.Empty:
            pass
        self._refresh_build_cancel_button()
        self.after(100, self._process_queue)