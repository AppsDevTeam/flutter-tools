# src/logic/build_common.py
import os
import subprocess
import re
import platform
import time
import glob
from datetime import date

from ..constants import ADT_PROJECT_CONFIG_FILENAME, KEY_FLAVOR, KEY_ENV, KEY_BUILD_MODE
from .release_notes import write_release_notes_with_claude, missing_releases, raw_section, _git_log
from . import build_session

CHANGELOG_FILENAME = "CHANGELOG.md"

# Prefixy commit messages, které generuje sám tool (bump verze, symbols upload,
# web/desktop build commit, atd.). Při generování changelogu je vyřazujeme
# z `git log`, ať se neopakují jako "user changes" v dalších verzích.
_TOOL_COMMIT_PREFIXES_REGEX = r'^(Version|Web Build|Desktop Build|Symbols|Cocoapods|Build) '  # viz release_notes.TOOL_COMMIT_PREFIXES_REGEX

def to_camel_case(s):
    """Převede string (např. 'prerelease') na CamelCase ('Prerelease')."""
    if not s: return ""
    return s[0].upper() + s[1:].lower()

def execute_command(command, logger, title="", working_dir=None, log_stdout=True, extra_env=None):
    """
    Spustí externí příkaz a loguje jeho výstup. [extra_env] doplní proměnné prostředí
    příkazu — tudy jdou tajné hodnoty (tokeny), které se nesmí objevit v logu příkazu.

    Během buildu (aktivní build_session) jde příkaz přerušit: po přerušení se nespustí
    a běžící příkaz se ukončí i s potomky; v obou případech vyhodí BuildCancelled.
    """
    session = build_session.current()
    if session:
        session.check()

    if title:
        logger.header(f"\n--- {title} ---")
    
    logger.info(f"🔧 Spouštím v '{working_dir or os.getcwd()}': {' '.join(command)}")
    
    startupinfo = None
    if os.name == 'nt':
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', bufsize=1, startupinfo=startupinfo,
            cwd=working_dir,
            env={**os.environ, **extra_env} if extra_env else None,
            **(session.popen_kwargs() if session else {}),
        )
    except FileNotFoundError:
        logger.error(f"PŘÍKAZ NENALEZEN: Příkaz '{command[0]}' nebyl nalezen.")
        return -1, f"PŘÍKAZ NENALEZEN: {command[0]}"
    except Exception as e:
        logger.error(f"CHYBA PŘI VYKONÁNÍ: {e}")
        return -1, str(e)

    if session:
        session.register_process(process)
    output_lines = []
    try:
        for line in iter(process.stdout.readline, ''):
            if log_stdout:
                logger.raw(line)
            output_lines.append(line)

        process.stdout.close()
        process.wait()
        return_code = process.returncode
    except Exception as e:
        logger.error(f"CHYBA PŘI VYKONÁNÍ: {e}")
        process.kill()
        process.wait()
        return_code = -1
    finally:
        if session:
            session.unregister_process(process)

    if session:
        session.check()
    return return_code, "".join(output_lines)

def parse_env_file(logger, filepath=ADT_PROJECT_CONFIG_FILENAME):
    """Načte .env soubor a vrátí slovník."""
    env_vars = {}
    if not os.path.exists(filepath):
        logger.warn(f"Soubor {filepath} nenalezen, nelze načíst env proměnné.")
        return env_vars
        
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                match = re.match(r'^\s*([\w.-]+)\s*=\s*(.*)\s*$', line)
                if match:
                    key, value = match.groups()
                    if (value.startswith('"') and value.endswith('"')) or \
                       (value.startswith("'") and value.endswith("'")):
                        value = value[1:-1]
                    env_vars[key] = value
    except Exception as e:
        logger.error(f"Chyba při čtení {filepath}: {e}")
    
    return env_vars

def resolve_value(base_key, flavor, env, env_vars):
    key_fe = f"{base_key}_{flavor}_{env}"
    if flavor and env and key_fe in env_vars: return env_vars[key_fe]
    key_f = f"{base_key}_{flavor}"
    if flavor and key_f in env_vars: return env_vars[key_f]
    key_e = f"{base_key}_{env}"
    if env and key_e in env_vars: return env_vars[key_e]
    if base_key in env_vars: return env_vars[base_key]
    return None

def resolve_dart_defines(logger, flavor, env, env_vars):
    logger.info("--- Zpracovávám DART DEFINES ---")
    dart_defines = []
    define_keys = set()
    firebase_keys = set()
    for key in env_vars.keys():
        if key.startswith("DART_DEFINES_"):
            rest = key[len("DART_DEFINES_"):]
            base_name = rest
            if flavor and env and rest.endswith(f"_{flavor}_{env}"):
                base_name = rest[:-len(f"_{flavor}_{env}")]
            elif flavor and rest.endswith(f"_{flavor}"):
                base_name = rest[:-len(f"_{flavor}")]
            elif env and rest.endswith(f"_{env}"):
                base_name = rest[:-len(f"_{env}")]
            define_keys.add(base_name)
        elif key.startswith("FIREBASE_APP_ID_"):
            firebase_keys.add("FIREBASE_APP_ID")

    # Remove keys that are suffixed variants of a shorter key already in the set.
    # E.g. if both 'SHOW_BANNER' and 'SHOW_BANNER_prod' are present, drop 'SHOW_BANNER_prod'.
    define_keys = {
        k for k in define_keys
        if not any('_'.join(k.split('_')[:i]) in define_keys for i in range(1, len(k.split('_'))))
    }

    for base_key in define_keys:
        value = resolve_value(f"DART_DEFINES_{base_key}", flavor, env, env_vars)
        if value is not None:
            logger.info(f"   -> {base_key} = {value}")
            dart_defines.append(f"--dart-define={base_key}={value}")
    
    for base_key in firebase_keys:
        value = resolve_value(base_key, flavor, env, env_vars)
        if value is not None:
            logger.info(f"   -> {base_key} = {value}")
            dart_defines.append(f"--dart-define={base_key}={value}")

    # DART_DEFINE_FILES sype do buildu cely .json/.env soubor pres
    # --dart-define-from-file. Hodi se na skupinu hodnot, ktere patri k sobe a
    # nesmi se dostat do buildu jineho flavoru (napr. demo ucet jednoho produktu).
    # Oproti vypisu jednotlivych DART_DEFINES_* klicu tim hodnoty zustanou na
    # jednom miste, na ktere se odkazuje i launch.json v IDE.
    #
    # Prefix se zamerne lisi od "DART_DEFINES_", takze tenhle klic neprojde
    # scanem vyse ("DART_DEFINE_FILES_x".startswith("DART_DEFINES_") je False).
    #
    # Flavor, ktery klic nema, nedostane nic — resolve_value vrati None a zadny
    # argument se neprida.
    define_file = resolve_value("DART_DEFINE_FILES", flavor, env, env_vars)
    if define_file:
        if os.path.exists(define_file):
            logger.info(f"   -> dart-define-from-file = {define_file}")
            dart_defines.append(f"--dart-define-from-file={define_file}")
        else:
            # Tise preskocit nelze: build by probehl, jen by v nem chybely hodnoty
            # a projevilo by se to az za behu aplikace.
            logger.error(f"DART_DEFINE_FILES odkazuje na neexistujici soubor: {define_file}")
            raise FileNotFoundError(define_file)

    return dart_defines

def get_version_from_pubspec(logger, log=True):
    try:
        with open('pubspec.yaml', 'r', encoding='utf-8') as f:
            content = f.read()
        match = re.search(r'^(version:\s*)(\d+\.\d+\.\d+)\+(\d+)', content, re.MULTILINE)
        if not match:
            if log: logger.error("Verze v pubspec.yaml nemá očekávaný formát.")
            return None, None, None
        full_prefix = match.group(1)
        version_name = match.group(2)
        build_number = match.group(3)
        if log: logger.info(f"ℹ️ Nalezena verze v pubspec.yaml: {version_name}+{build_number}")
        return f"{full_prefix}{version_name}+{build_number}", version_name, build_number
    except FileNotFoundError:
        if log: logger.warn("⚠️ Soubor 'pubspec.yaml' nenalezen.")
    except Exception as e:
        if log: logger.error(f"❌ Chyba při čtení pubspec.yaml: {e}")
    return None, None, None

def get_version_parts(version_name):
    """Rozdělí verzi (1.2.3) na major, minor, patch."""
    try:
        parts = version_name.split('.')
        return parts[0], parts[1], parts[2]
    except:
        return "0", "0", "0"

def calculate_bump(version_name_str, build_number_str, strategy):
    from ..constants import BUMP_MAJOR, BUMP_MINOR, BUMP_PATCH, BUMP_BUILD, BUMP_NONE
    try:
        major, minor, patch = [int(p) for p in version_name_str.split('.')]
        new_build_number = int(build_number_str) + 1

        if strategy == BUMP_MAJOR:
            major += 1; minor = 0; patch = 0
        elif strategy == BUMP_MINOR:
            minor += 1; patch = 0
        elif strategy == BUMP_PATCH:
            patch += 1
        elif strategy == BUMP_BUILD:
            pass
        elif strategy == BUMP_NONE:
            return version_name_str, build_number_str

        # Kaskádové překlopení (99 -> 0 a +1 výše)
        if patch >= 100:
            patch = 0
            minor += 1
        if minor >= 100:
            minor = 0
            major += 1

        new_version_name = f"{major}.{minor}.{patch}"
        return new_version_name, str(new_build_number)
    except Exception:
        return version_name_str, build_number_str

def bump_version(logger, strategy):
    logger.header(f"--- Povyšuji verzi (Strategie: {strategy}) ---")
    current_version_line, version_name, build_number = get_version_from_pubspec(logger, log=False)
    if not current_version_line:
        logger.error("Povýšení verze selhalo: nelze načíst aktuální verzi.")
        return None, None 

    try:
        new_version_name, new_build_number = calculate_bump(version_name, build_number, strategy)
        
        if (version_name, build_number) == (new_version_name, new_build_number):
            logger.info("Strategie 'Nepovyšovat', verze zůstává stejná.")
            return version_name, build_number

        prefix = current_version_line.split(version_name)[0]
        new_version_line = f"{prefix}{new_version_name}+{new_build_number}"
        
        with open('pubspec.yaml', 'r', encoding='utf-8') as f: content = f.read()
        content = content.replace(current_version_line, new_version_line, 1)
        # newline='\n' brání tomu, aby Python na Windows přepsal celý soubor LF→CRLF
        with open('pubspec.yaml', 'w', encoding='utf-8', newline='\n') as f: f.write(content)
            
        logger.success(f"Verze povýšena z {version_name}+{build_number} na {new_version_name}+{new_build_number}")
        return new_version_name, new_build_number
    except Exception as e:
        logger.error(f"Chyba při povyšování verze: {e}")
        return None, None
    
def revert_pubspec_version(logger, original_version_line):
    """Vrátí pubspec.yaml na původní verzi v případě chyby."""
    logger.warn(f"Vracím původní verzi do pubspec.yaml: {original_version_line.strip()}")
    try:
        # Přečteme aktuální (povýšenou) verzi, abychom ji mohli najít a nahradit
        current_version_line, _, _ = get_version_from_pubspec(logger, log=False)
        if not current_version_line:
            logger.error("Rollback selhal: nelze najít aktuální řádek verze.")
            return

        with open('pubspec.yaml', 'r', encoding='utf-8') as f:
            content = f.read()
        
        # Nahradíme aktuální (špatnou) verzi původní (dobrou) verzí
        content = content.replace(current_version_line, original_version_line, 1)

        # newline='\n' brání tomu, aby Python na Windows přepsal celý soubor LF→CRLF
        with open('pubspec.yaml', 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
            
        logger.success("Pubspec.yaml byl úspěšně vrácen do původního stavu.")
        
    except Exception as e:
        logger.error(f"Kritická chyba při rollbacku verze: {e}")

def snapshot_changelog():
    """
    Obsah CHANGELOG.md před aktualizací, aby šel po neúspěšném buildu vrátit
    (restore_changelog). None = soubor neexistoval.
    """
    if not os.path.exists(CHANGELOG_FILENAME):
        return None
    with open(CHANGELOG_FILENAME, 'r', encoding='utf-8') as f:
        return f.read()

def restore_changelog(logger, original_content):
    """
    Vrátí CHANGELOG.md do stavu před buildem: původní obsah, nebo soubor smaže,
    pokud předtím neexistoval. Jinak by po neúspěšném buildu v changelogu zůstala
    sekce verze, která nevyšla (verze v pubspec.yaml se přitom vrací).
    """
    try:
        if original_content is None:
            if os.path.exists(CHANGELOG_FILENAME):
                os.remove(CHANGELOG_FILENAME)
                logger.warn(f"{CHANGELOG_FILENAME} vytvořený tímto buildem byl smazán.")
            return
        with open(CHANGELOG_FILENAME, 'w', encoding='utf-8', newline='\n') as f:
            f.write(original_content)
        logger.warn(f"{CHANGELOG_FILENAME} byl vrácen do stavu před buildem.")
    except Exception as e:
        logger.error(f"Nepodařilo se vrátit {CHANGELOG_FILENAME}: {e}")

def update_changelog(logger, version_name, build_number, via_claude=False, env_vars=None, review_tickets=None):
    """
    Doplní do CHANGELOG.md sekci pro aktuální verzi+build_number.

    - Pokud soubor neexistuje, vytvoří ho s hlavičkou "# Changelog".
    - Pokud sekce pro stejnou verzi+build_number už existuje, NIC nedělá
      (idempotence — opakovaný build téže verze, např. apk → ipa → appbundle,
      nepřidá entry vícekrát).
    - via_claude=True: záznam nejdřív zkusí sepsat Claude podle pravidel
      v .claude/commands/release-notes.md projektu (viz release_notes.py).
      Když to z jakéhokoli důvodu nevyjde, pokračuje se výpisem git log níže.
      `review_tickets` = dialog z UI pro opravu odkazů na tikety v záznamu od Clauda.
    - Range commitů = od posledního commitu, který modifikoval CHANGELOG.md,
      do HEAD (resp. od počátku repa, pokud nikdy nebyl modifikován).
    - Z range vyhazuje vlastní tool commity (Version, Symbols, Cocoapods, ...).

    Vrací True při úspěchu (i pokud nic nezapsal — to není chyba).
    """
    logger.header(f"--- Aktualizuji {CHANGELOG_FILENAME} ---")

    new_version_str = f"{version_name}+{build_number}"
    today = date.today().isoformat()
    section_header = f"## [{new_version_str}]"

    existing = None
    if os.path.exists(CHANGELOG_FILENAME):
        try:
            with open(CHANGELOG_FILENAME, 'r', encoding='utf-8') as f:
                existing = f.read()
        except Exception as e:
            logger.error(f"Chyba při čtení {CHANGELOG_FILENAME}: {e}")
            return False

        if section_header in existing:
            logger.info(f"ℹ️ Sekce [{new_version_str}] už v {CHANGELOG_FILENAME} existuje — přeskakuji.")
            return True

    # Range: od posledního commitu modifikujícího CHANGELOG.md do HEAD.
    # Pokud soubor v gitu nikdy nebyl, rangem je celá historie.
    # `core.quotepath=false` zajistí, že non-ASCII znaky (č, š, ě, ...)
    # ve výstupu nebudou escapované jako \xc4\x8d (default na Windows).
    range_arg = "HEAD"
    if existing:
        ret_code, out = execute_command(
            ['git', '-c', 'core.quotepath=false', 'log', '-1', '--format=%H', '--', CHANGELOG_FILENAME],
            logger, log_stdout=False
        )
        last_sha = out.strip() if ret_code == 0 else ""
        if last_sha:
            range_arg = f"{last_sha}..HEAD"

    # Buildy s vypnutým changelogem nechaly v rozsahu vydané verze bez záznamu — každá
    # dostane vlastní sekci, commity za poslední z nich patří nové verzi.
    releases, new_start = missing_releases(range_arg, existing)
    new_range = f"{new_start}..HEAD" if new_start else range_arg
    for r in releases:
        logger.info(f"ℹ️ Vydaná verze bez záznamu: {r['version']} ({r['date']}), commity {r['range']}")

    if via_claude:
        if write_release_notes_with_claude(logger, new_version_str, env_vars, releases=releases, new_range=new_range,
                                           review_tickets=review_tickets):
            return True
        logger.info("ℹ️ Pokračuji výpisem commitů z git log.")
        # Claude mohl soubor rozepsat a skončit v půlce — výpis se skládá nad
        # tím, co je na disku teď, ne nad verzí načtenou před jeho během.
        if os.path.exists(CHANGELOG_FILENAME):
            with open(CHANGELOG_FILENAME, 'r', encoding='utf-8') as f:
                existing = f.read()

    new_commits = _git_log(new_range, invert_tool_commits=True)
    if new_commits is None:
        logger.error("Nepodařilo se získat git log pro changelog.")
        return False
    if not new_commits and not releases:
        logger.info("ℹ️ Žádné nové uživatelské commity od poslední aktualizace changelogu — sekce nebude přidána.")
        return True

    # Nejnovější nahoře: nová verze, pod ní dosud nezapsané vydané verze od nejnovější.
    sections = []
    if new_commits:
        sections.append(raw_section(new_version_str, today, new_range))
    for r in reversed(releases):
        sections.append(raw_section(r['version'], r['date'], r['range']))
    new_section = "".join(sections)

    try:
        if existing is None:
            content = "# Changelog\n\n" + new_section
        else:
            # Vložit před první existující sekci (## ...), jinak za případnou
            # top-level hlavičku, jinak prepend.
            marker = "\n## "
            if marker in existing:
                idx = existing.index(marker)
                content = existing[:idx + 1] + new_section + existing[idx + 1:]
            elif existing.lstrip().startswith("# "):
                content = existing.rstrip() + "\n\n" + new_section
            else:
                content = new_section + existing

        # newline='\n' zajistí konzistentní LF na všech platformách
        with open(CHANGELOG_FILENAME, 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
    except Exception as e:
        logger.error(f"Chyba při zápisu {CHANGELOG_FILENAME}: {e}")
        return False

    action = "vytvořen" if existing is None else "aktualizován"
    written = ([new_version_str] if new_commits else []) + [r['version'] for r in reversed(releases)]
    logger.success(f"✅ {CHANGELOG_FILENAME} {action}, přidány sekce [{'], ['.join(written)}].")
    return True

def perform_git_push(logger, params, version_name, build_number, actions_performed):
    """Commit a push. Vrací True, když je HEAD na serveru (push prošel, nebo nebylo co commitovat)."""
    logger.header("--- Nahrávám změny na Git ---")
    ret_code, status_output = execute_command(['git', 'status', '-s'], logger, log_stdout=False)
    if ret_code != 0:
        logger.error("Chyba při kontrole stavu Gitu. Push přeskočen.")
        return False
    if not any(actions_performed.values()) and not status_output.strip():
        logger.info("Nebyly nalezeny žádné změny v Gitu ani provedeny žádné akce. Commit přeskočen.")
        return True
    
    commit_prefix = ""
    if actions_performed["version"]: commit_prefix = "Version"
    elif actions_performed.get("web_added"): commit_prefix = "Web Build" 
    elif actions_performed.get("desktop_added"): commit_prefix = "Desktop Build"
    elif actions_performed["symbols"]: commit_prefix = "Symbols"
    elif actions_performed["cocoapods"]: commit_prefix = "Cocoapods"
    else: commit_prefix = "Build"

    commit_env = f" -{params.get('env')}" if params.get('env') else ""
    # Flavor bez env suffixu — env je v commit message už jako " -prod" na konci,
    # takže "tapygoProd" by ho zdvojilo. Projekty bez flavorů dostanou stejný
    # tvar jako dosud.
    commit_flavor = f" {params.get(KEY_FLAVOR)}" if params.get(KEY_FLAVOR) else ""
    version_name_clean = version_name.split('+')[0]
    commit_message = (
        f"{commit_prefix}{commit_flavor} {params.get('build_type')} "
        f"{version_name_clean} ({build_number}){commit_env}"
    )
    
    logger.info(f"Commituji: {commit_message}")
    execute_command(['git', 'add', '.'], logger)
    ret_code, _ = execute_command(['git', 'commit', '-m', commit_message], logger)
    
    if ret_code != 0:
        logger.warn("Git commit selhal (možná nebyly žádné změny k commitu).")
        return False

    logger.info("Provádím git push...")
    ret_code, _ = execute_command(['git', 'push'], logger)
    if ret_code == 0:
        logger.success("Git push úspěšný.")
        return True
    logger.error("Git push selhal.")
    return False

def open_output_folder(logger, build_type, output_dir=None):
    """Otevře složku s výstupem v průzkumníku."""
    path_to_open = output_dir
    os_name = platform.system()
    
    if not path_to_open:
        # Výchozí cesty
        if build_type == 'apk': path_to_open = 'build/app/outputs/flutter-apk'
        elif build_type == 'appbundle': path_to_open = 'build/app/outputs/bundle'
        elif build_type == 'ipa': path_to_open = 'build/ios/archive'
        elif build_type == 'web': path_to_open = 'build/web'
        elif build_type == 'windows': path_to_open = 'build/windows'
        elif build_type == 'linux': path_to_open = 'build/linux' 
        elif build_type == 'macos': path_to_open = 'build/macos/Build/Products'
    
    if not os.path.isdir(path_to_open):
        logger.error(f"Adresář pro otevření neexistuje: {path_to_open}")
        return

    logger.info(f"Otevírám složku: {path_to_open}")
    try:
        if os_name == 'Darwin':
            if build_type == 'ipa' and os.path.exists(os.path.join(path_to_open, 'Runner.xcarchive')):
                 archive_path = os.path.join(path_to_open, 'Runner.xcarchive')
                 execute_command(['open', archive_path], logger)
            else:
                execute_command(['open', path_to_open], logger)
        elif os_name == 'Windows':
            os.startfile(os.path.abspath(path_to_open))
        elif os_name == 'Linux':
            execute_command(['xdg-open', path_to_open], logger)
    except Exception as e:
        logger.error(f"Nepodařilo se otevřít složku: {e}")

def wait_for_paths(logger, files, timeout=5):
    """
    Čeká, dokud soubory (dané absolutní nebo relativní cestou) neexistují.
    """
    logger.info(f"Čekám na soubory (timeout {timeout}s)...")
    start_time = time.time()
    while time.time() - start_time < timeout:
        missing = [f for f in files if not os.path.exists(f)]
        if not missing:
            return True
        time.sleep(0.5)
    return False

def wait_for_glob(logger, pattern, timeout=5):
    """
    Čeká, dokud glob pattern nenajde alespoň jeden soubor.
    """
    logger.info(f"Čekám na soubory podle vzoru '{pattern}' (timeout {timeout}s)...")
    start_time = time.time()
    while time.time() - start_time < timeout:
        files = glob.glob(pattern, recursive=True)
        if files:
            return files # Vrátí seznam nalezených
        time.sleep(0.5)
    return []

def get_pubspec_name(logger):
    """
    Přečte název aplikace ze souboru pubspec.yaml (řádek 'name: ...').
    """
    try:
        with open('pubspec.yaml', 'r', encoding='utf-8') as f:
            for line in f:
                if line.startswith('name:'):
                    # name: moje_aplikace -> moje_aplikace
                    return line.split(':')[1].strip()
    except Exception as e:
        logger.error(f"Chyba při čtení názvu z pubspec.yaml: {e}")
    return None

def artifact_base_name(app_name, flavor, env, mode, version):
    """
    Název výstupního souboru (APK, AAB, web ZIP) bez přípony:
    `[<flavor>-][<env>-]<app_name>-<version>[-<mode>]`, např. `tapygo-prod-flutter_cashregister-1.2.3+45`.

    Flavor a env jsou na začátku, protože se jimi liší buildy jednoho projektu — Finder,
    Slack i výběr souboru v telefonu dlouhé názvy zkracují a rozdíl až uprostřed nebo
    na konci pak není vidět. Mode se uvádí jen mimo release.
    `version` je `<verze>+<build>`; purge sem dává glob vzor místo konkrétní verze.
    """
    mode_lc = (mode or "").lower()
    mode_part = mode_lc if mode_lc != "release" else ""
    parts = [flavor, (env or "").lower(), app_name, version, mode_part]

    return "-".join(p for p in parts if p)

def get_artifact_base_name(logger, params):
    """
    Název výstupního souboru tohoto buildu bez přípony (viz `artifact_base_name`).
    Jméno aplikace je `name` z pubspec.yaml, aby se nemuselo nic nastavovat.
    Vrací None, když pubspec.yaml `name` nemá.
    """
    app_name = get_pubspec_name(logger)
    if not app_name:
        logger.error("V pubspec.yaml chybí 'name:' — není z čeho složit název výstupního souboru.")
        return None

    version = f"{params.get('_version_name')}+{params.get('_build_number')}"

    return artifact_base_name(
        app_name, params.get(KEY_FLAVOR), params.get(KEY_ENV), params.get(KEY_BUILD_MODE), version
    )