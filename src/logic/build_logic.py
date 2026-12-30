# src/logic/build_logic.py
import os
import re
from tkinter import messagebox

from ..constants import (
    ADT_PROJECT_CONFIG_FILENAME, PRESET_MANUAL,
    KEY_BUILD_TYPE, KEY_BUILD_MODE, KEY_FLAVOR, KEY_ENV,
    KEY_BUMP_STRATEGY, BUMP_NONE,
    KEY_GIT_PUSH, KEY_DISABLE_OBFUSCATION, KEY_UPLOAD_SYMBOLS,
    KEY_INSTALL_COCOAPODS, KEY_CHECK_SQLITE_WEB, KEY_UPDATE_CHANGELOG,
    KEY_CHANGELOG_VIA_CLAUDE, KEY_WEB_ZIP, KEY_WEB_DEPLOY, KEY_UPLOAD_APP_STORE,
    KEY_APK_SHA256
)
from .build_common import (
    execute_command, parse_env_file, resolve_dart_defines,
    get_version_from_pubspec, bump_version, perform_git_push,
    open_output_folder, revert_pubspec_version,
    to_camel_case, get_version_parts, update_changelog,
    snapshot_changelog, restore_changelog
)
from .build_android import run_android_tasks_post_build, purge_stale_artifacts
from .android_snapshot_check import purge_native_libs_cache
from .build_ios import run_ios_tasks_pre_build, run_ios_tasks_post_build, upload_to_app_store_connect
from .build_web import run_web_tasks_pre_build, run_web_tasks_post_build, uses_resources_cdn
from . import build_session
from .build_session import BuildCancelled, BuildSession, PARAM_BUILD_SESSION
from .release_notes import PARAM_REVIEW_TICKETS
from .build_desktop import run_desktop_tasks_post_build
from .dart_symbols import has_symbol_files, invalidate_aot_cache
from .prebuild_checks import decrypt_hint, find_stale_sops_secrets, verify_android_signing
from .crash_reporting import PROVIDER_GLITCHTIP, GlitchTipSettings, get_provider, release_dart_define, verify_glitchtip
from .web_deploy import read_deploy_stage, deploy_web


class _RollbackState:
    """Co build změnil a při selhání nebo přerušení se má vrátit."""

    def __init__(self, session):
        self.session = session
        self.original_version_line = None
        # Stav CHANGELOG.md před aktualizací; changelog_snapshot_taken říká, že se
        # changelog měnil a má se vrátit (None je i platný stav „neexistoval“).
        self.original_changelog = None
        self.changelog_snapshot_taken = False


def run_flutter_build_logic(params, logger):
    """
    Hlavní orchestrátor buildu. Build jde z UI přerušit přes BuildSession
    (params[PARAM_BUILD_SESSION]); přerušený i neúspěšný build vrátí projekt
    do stavu před buildem. Po začátku commitu a pushe už přerušit nejde.
    """
    session = params.get(PARAM_BUILD_SESSION) or BuildSession()
    state = _RollbackState(session)
    build_session.activate(session)
    try:
        _run_build(params, logger, state)
    except BuildCancelled:
        logger.warn("\n⏹ Build přerušen — vracím změny...")
        _rollback(params, logger, state)
        logger.warn("⏹ Build přerušen, projekt je ve stavu před buildem.")
    except Exception as e:
        if session.irreversible:
            # Commit / push už proběhl, verze a changelog v něm jsou — nic se nevrací.
            logger.error(f"\n❌ Neočekávaná chyba po začátku commitu a pushe: {e}")
        else:
            _handle_failure(params, logger, state, f"Neočekávaná chyba: {e}")
    finally:
        build_session.deactivate()
        session.discard_backups()


def _run_prebuild_checks(logger, build_type, flavor, env, build_mode):
    """Ověří dešifrované secrets a podepisování Androidu. False = build zrušit."""
    sops_problems = find_stale_sops_secrets()
    if sops_problems:
        logger.header("--- Dešifrované secrets neodpovídají zašifrovaným ---")
        for problem in sops_problems:
            logger.warn(f"   ⚠️ {problem}")
        logger.warn(decrypt_hint())
        listed = "\n".join(f"• {problem}" for problem in sops_problems)
        if not messagebox.askyesno(
            "Zastaralé secrets",
            f"{listed}\n\n{decrypt_hint()}\n\n"
            f"Ano = pokračovat i tak\nNe = zrušit build (nic se nezměnilo)",
            icon='warning'
        ):
            return False

    if build_type in ('apk', 'appbundle') and build_mode != 'debug':
        failure = verify_android_signing(logger, flavor, env, build_mode)
        if failure:
            logger.error(f"Podepisování selže:\n{failure}")
            if sops_problems:
                logger.error(decrypt_hint())
            return False

    return True


def _handle_failure(params, logger, state, message):
    """Zpracuje chybu buildu a provede rollback, pokud je třeba."""
    logger.error(f"\n❌ {message}")
    _rollback(params, logger, state)
    logger.error("Build byl ukončen s chybou.")


def _rollback(params, logger, state):
    """Vrátí verzi, changelog a soubory ze žurnálu session do stavu před buildem."""
    # Bez aktivní session vracení nepřeruší execute_command ani po přerušení buildu.
    build_session.deactivate()

    bump_strategy = params.get(KEY_BUMP_STRATEGY, BUMP_NONE)
    if bump_strategy != BUMP_NONE and state.original_version_line:
        revert_pubspec_version(logger, state.original_version_line)

    if state.changelog_snapshot_taken:
        restore_changelog(logger, state.original_changelog)

    state.session.restore(logger)


def _run_build(params, logger, state):
    """Kroky buildu. Selhání řeší přes _handle_failure, přerušení vyhodí BuildCancelled."""
    session = state.session
    build_type = params.get(KEY_BUILD_TYPE, "apk")

    def _handle_failure_here(message):
        _handle_failure(params, logger, state, message)

    # --------------------------------------------------------------------------
    # 1. Příprava proměnných
    # --------------------------------------------------------------------------
    
    build_mode = params.get(KEY_BUILD_MODE, "release")
    flavor = params.get(KEY_FLAVOR)
    env = params.get(KEY_ENV)
    
    actions_performed = {
        "version": False, "cocoapods": False, "symbols": False,
        "web_check": False, "web_added": False, "desktop_added": False,
        "changelog": False,
    }

    # Diagnostický log klíčových flagů — usnadňuje ladění případů,
    # kdy se v UI něco vypne, ale build se přesto chová jako by bylo zapnuto.
    logger.info(
        f"📋 Build flags: git_push={params.get(KEY_GIT_PUSH, False)}, "
        f"update_changelog={params.get(KEY_UPDATE_CHANGELOG, False)}, "
        f"changelog_via_claude={params.get(KEY_CHANGELOG_VIA_CLAUDE, False)}, "
        f"bump={params.get(KEY_BUMP_STRATEGY, BUMP_NONE)}, "
        f"obfuscation={'OFF' if params.get(KEY_DISABLE_OBFUSCATION, False) else 'ON'}, "
        f"symbols={params.get(KEY_UPLOAD_SYMBOLS, False)}, "
        f"cocoapods={params.get(KEY_INSTALL_COCOAPODS, False)}"
    )
    if build_type == 'apk':
        logger.info(f"📋 APK: sha256={params.get(KEY_APK_SHA256, True)}")
    if build_type == 'ipa':
        logger.info(f"📋 iOS: upload_app_store={params.get(KEY_UPLOAD_APP_STORE, False)}")
    if build_type == 'web':
        logger.info(
            f"📋 Web: zip={params.get(KEY_WEB_ZIP, True)}, deploy={params.get(KEY_WEB_DEPLOY, False)}"
        )

    if params.get(KEY_UPDATE_CHANGELOG, False) and not params.get(KEY_GIT_PUSH, False):
        logger.info("ℹ️ Changelog se aktualizuje, ale git push je vypnutý — změny zůstanou jen v pracovním adresáři.")

    # Načtení environment proměnných HNED, protože je potřebujeme pro iOS pre-build
    env_vars = parse_env_file(logger)

    # Služba pro hlášení pádů (firebase / glitchtip / none) určuje nahrávání symbolů
    # a to, jestli iOS build vyžaduje GoogleService-Info.plist.
    crash_provider = get_provider(logger, flavor, env, env_vars)
    params["_crash_provider"] = crash_provider
    logger.info(f"📋 Hlášení pádů: {crash_provider}")

    # GlitchTip se ověří hned, ne až po buildu: se špatným tokenem nebo projektem by build doběhl
    # a symboly / source mapy by se nenahrály (a source mapy z webu se po pokusu mažou).
    if (crash_provider == PROVIDER_GLITCHTIP and params.get(KEY_UPLOAD_SYMBOLS, False)
            and build_type in ['apk', 'appbundle', 'ipa', 'web']):
        logger.header("--- Ověřuji GlitchTip ---")
        settings = GlitchTipSettings.resolve(logger, params, env_vars)
        ok, message = verify_glitchtip(settings) if settings else (False, "Chybí nastavení GlitchTipu.")
        if ok:
            logger.success(message)
        else:
            logger.error(message)
            if not messagebox.askyesno(
                "GlitchTip",
                f"{message}\n\nAno = pokračovat bez nahrání symbolů\nNe = zrušit build (nic se nezměnilo)",
                icon='warning'
            ):
                logger.error("Build zrušen před začátkem, verze ani soubory se nezměnily.")
                return
            params[KEY_UPLOAD_SYMBOLS] = False
            logger.warn("Pokračuji bez nahrání symbolů.")

    session.check()

    # --- KROK 0: Kontroly, na kterých by build jinak spadl až na konci ---
    # Hned na začátku, ať chyba přijde po pár sekundách; verze ani soubory se ještě nezměnily.
    if not _run_prebuild_checks(logger, build_type, flavor, env, build_mode):
        logger.error("Build zrušen před začátkem, verze ani soubory se nezměnily.")
        return

    # --- KROK 1: Spuštění flutter pub get ---
    ret_code, _ = execute_command(['flutter', 'pub', 'get'], logger, title="Spouštím flutter pub get")
    if ret_code != 0:
        logger.error("flutter pub get selhal. Build byl přerušen.")
        return

    # --- KROK 2: Načtení verze ---
    full_ver_line, version_name, build_number = get_version_from_pubspec(logger)
    if not full_ver_line:
        logger.error("Chyba: Nelze pokračovat bez platné verze v pubspec.yaml.")
        return
    
    state.original_version_line = full_ver_line

    # --- KROK 3: Povýšení verze ---
    strategy = params.get(KEY_BUMP_STRATEGY, BUMP_NONE)
    if strategy != BUMP_NONE:
        new_name, new_build = bump_version(logger, strategy)
        if new_name:
            version_name = new_name
            build_number = new_build
            actions_performed["version"] = True
        else:
            logger.error("Povýšení verze selhalo. Pokračuji s původní verzí.")

    params["_version_name"] = version_name
    params["_build_number"] = build_number

    # --- KROK 3.5: Aktualizace CHANGELOG.md ---
    if params.get(KEY_UPDATE_CHANGELOG, False):
        session.check()
        try:
            state.original_changelog = snapshot_changelog()
            state.changelog_snapshot_taken = True
        except Exception as e:
            logger.warn(f"Nepodařilo se uložit stav changelogu pro případné vrácení: {e}")
        if update_changelog(
            logger, version_name, build_number,
            via_claude=params.get(KEY_CHANGELOG_VIA_CLAUDE, False),
            env_vars=env_vars,
            review_tickets=params.get(PARAM_REVIEW_TICKETS),
        ):
            actions_performed["changelog"] = True
        else:
            logger.warn("Aktualizace changelogu selhala — pokračuji v buildu.")

    # --- KROK 4: Platform-specific úkoly PŘED buildem ---
    session.check()
    if build_type == 'ipa':
        # Zde se řeší CocoaPods a Plist
        success = run_ios_tasks_pre_build(logger, params, env_vars)
        if not success:
            _handle_failure_here("Příprava iOS selhala.")
            return
        if params.get(KEY_INSTALL_COCOAPODS, False):
            actions_performed["cocoapods"] = True
    elif build_type == 'web':
        run_web_tasks_pre_build(logger)

    # --- KROK 5: Sestavení Flutter příkazu (NOVÁ LOGIKA) ---
    
    dart_defines = resolve_dart_defines(logger, flavor, env, env_vars)

    # GlitchTip: aplikace dostane název vydání, ke kterému se nahrají symboly / source mapy.
    if crash_provider == PROVIDER_GLITCHTIP:
        package_name = env_vars.get("PACKAGE_NAME")
        if package_name:
            release_define = release_dart_define(package_name, version_name, build_number)
            logger.info(f"   -> {release_define.replace('--dart-define=', '')}")
            dart_defines.append(release_define)
        else:
            logger.warn("PACKAGE_NAME chybí, SENTRY_RELEASE se aplikaci nepředá.")
    
    build_command = ['flutter', 'build', build_type, f'--{build_mode}']

    # 5.1 Logika pro Target (-t)
    # Pokud je vybrán flavor, hledáme lib/main_flavor.dart
    target_file = "lib/main.dart" # Default
    if flavor:
        potential_target = f"lib/main_{flavor}.dart"
        if os.path.exists(potential_target):
            target_file = potential_target
            logger.info(f"Používám target: {target_file}")
        else:
            logger.warn(f"Target '{potential_target}' nenalezen, používám default 'lib/main.dart'")
    
    build_command.extend(['-t', target_file])

    # 5.2 Logika pro Flavor string (flavor + env camelcase)
    if flavor:
        env_camel = to_camel_case(env) # např. "Prerelease"
        
        # Web a desktop obvykle nepoužívají kombinované flavor názvy stejným způsobem jako Android/iOS
        # Ale pokud skript říká, že se má použít, tak ho použijeme.
        # Podle skriptu: if web or no env -> flavor, else -> flavorEnvCamel
        
        final_flavor_string = flavor
        if build_type != "web" and env:
             final_flavor_string = f"{flavor}{env_camel}"
             
        build_command.extend(['--flavor', final_flavor_string])
    
    # 5.3 Ostatní parametry
    # build_command.extend([f'--build-name={version_name}', f'--build-number={build_number}'])
    
    # 5.4 Logika pro Symboly a Obfuskaci (Dynamická cesta)
    is_mobile = build_type in ['apk', 'appbundle', 'ipa']

    if is_mobile and not params.get(KEY_DISABLE_OBFUSCATION, False):
        build_command.append('--obfuscate')
        
        # Výpočet cesty k symbolům (crashlytics/...)
        major, minor, patch = get_version_parts(version_name)
        
        symbols_flavor_part = ""
        if flavor:
            if build_type == "web" or not env:
                symbols_flavor_part = f"_{flavor}"
            else:
                symbols_flavor_part = f"_{flavor}_{env}"
        
        symbols_dir = f"crashlytics/{build_type}{symbols_flavor_part}_{major}_{minor}_{patch}"
        
        # Bez symbolů ve složce by Flutter mohl vzít snapshot z cache a symboly nezapsat
        # (viz dart_symbols.py) — typicky po rollbacku, který složku smazal.
        if not has_symbol_files(symbols_dir):
            invalidate_aot_cache(logger)

        # Vytvoření složky (pro jistotu); nová složka se při přerušení / selhání smaže
        build_session.track_new_dir("crashlytics")
        build_session.track_new_dir(symbols_dir)
        if not os.path.exists(symbols_dir):
            try:
                os.makedirs(symbols_dir)
            except Exception as e:
                logger.warn(f"Nepodařilo se vytvořit složku pro symboly: {e}")

        build_command.append(f'--split-debug-info={symbols_dir}')
        params["_symbols_dir"] = symbols_dir

        logger.info(f"Symboly budou uloženy do: {symbols_dir}")
    
    build_command.extend(dart_defines)

    # Web + GlitchTip: source mapy pro čitelné chyby; po nahrání se z build/web smažou.
    if (build_type == 'web' and crash_provider == PROVIDER_GLITCHTIP
            and params.get(KEY_UPLOAD_SYMBOLS, False)):
        build_command.append('--source-maps')
        params["_web_source_maps"] = True
        logger.info("Web build se source mapami (pro GlitchTip).")
    elif build_type == 'web' and params.get(KEY_UPLOAD_SYMBOLS, False):
        logger.info(f"Web: symboly (source mapy) se nahrávají jen do GlitchTipu, projekt má {crash_provider}.")

    if build_type == 'web' and not uses_resources_cdn(env_vars):
        build_command.append('--no-web-resources-cdn')
        logger.info("Web: CanvasKit z vlastního serveru (WEB_RESOURCES_CDN=false), bez Google CDN.")

    # 5.4 Smazání artefaktů z předchozích buildů
    # Přejmenované artefakty se v output adresáři hromadí a Flutter si při kontrole
    # odstripovaných debug symbolů umí vybrat ten starý (viz purge_stale_artifacts).
    if build_type in ['apk', 'appbundle']:
        purge_stale_artifacts(logger, build_type, flavor, env, build_mode)

    # 5.5 Vyčištění Gradle cache sloučených nativních knihoven
    # AGP je merguje inkrementálně a umí do artefaktu zabalit libapp.so z předchozího
    # buildu, případně ho pro některé ABI vynechat. Smazání cache stojí sekundy.
    if build_type in ['apk', 'appbundle'] and build_mode != 'debug':
        purge_native_libs_cache(logger, flavor, env, build_mode)

    # Spuštění buildu
    ret_code, _ = execute_command(build_command, logger, f"Spouštím Flutter Build ({build_type} - {build_mode})")
    
    if ret_code != 0:
        _handle_failure_here(f"Build selhal s chybovým kódem: {ret_code}")
        return

    symbols_dir = params.get("_symbols_dir")
    if symbols_dir and not has_symbol_files(symbols_dir):
        _handle_failure_here(
            f"Build nevytvořil Dart symboly ve '{symbols_dir}'. Obfuskovaný artefakt "
            f"bez symbolů nejde symbolikovat, proto se nepoužije."
        )
        return

    # --- KROK 6: Platform-specific úkoly PO buildu ---
    output_dir = None
    
    try:
        if build_type in ['apk', 'appbundle']:
            output_dir = run_android_tasks_post_build(logger, params, env_vars, actions_performed)
        elif build_type == 'ipa':
            output_dir = run_ios_tasks_post_build(logger, params, env_vars, actions_performed)
        elif build_type == 'web':
            output_dir = run_web_tasks_post_build(logger, params, env_vars, actions_performed)
            if output_dir is None: # Web verifikace selhala
                 _handle_failure_here("Web build zamítnut nebo selhal.")
                 return
        elif build_type in ['macos', 'linux', 'windows']:
            output_dir = run_desktop_tasks_post_build(logger, params, env_vars, actions_performed)
    except Exception as e:
        _handle_failure_here(f"Chyba při post-build úlohách: {e}")
        return

    # Commit a push (a nasazení webu) vrátit nejde — od teď se build nepřerušuje.
    # Přerušení, které přišlo do této chvíle, build ještě vrátí (vyhodí BuildCancelled).
    session.enter_irreversible()

    # --- KROK 7: Nahrání na Git ---
    pushed = False
    if params.get(KEY_GIT_PUSH, False):
        pushed = perform_git_push(logger, params, version_name, build_number, actions_performed)

    # --- KROK 7.5: Nasazení webu (server bere build z gitu, proto až po pushi) ---
    deploy_failed = False
    if build_type == 'web' and params.get(KEY_WEB_DEPLOY, False):
        stage = read_deploy_stage(flavor, env, env_vars)
        if not stage:
            logger.warn(f"Nasazení přeskočeno: v {ADT_PROJECT_CONFIG_FILENAME} chybí WEB_DEPLOY_STAGE pro tento build.")
        elif not pushed:
            logger.error("Nasazení přeskočeno: build není na gitu (push vypnutý nebo selhal).")
            deploy_failed = True
        elif not deploy_web(logger, stage):
            logger.warn("Build je hotový a na gitu, nasazení se nepovedlo (viz výše).")
            deploy_failed = True


    # --- KROK 7.6: Nahrání do App Store Connect (místo Distribute App v Xcode) ---
    uploaded = False
    upload_failed = False
    if build_type == 'ipa' and params.get(KEY_UPLOAD_APP_STORE, False):
        if build_mode != 'release':
            logger.warn(f"Nahrání do App Store Connect přeskočeno: build je {build_mode}, ne release.")
        elif upload_to_app_store_connect(logger, params):
            uploaded = True
        else:
            upload_failed = True

    # --- KROK 8: Otevření složky ---
    if uploaded:
        logger.info("IPA je v App Store Connect — archiv v Xcode neotevírám.")
    elif build_type == 'web' and not params.get(KEY_WEB_ZIP, True):
        # Web bez ZIPu jde na server přes git (Deployer), ručně se nic nepředává.
        logger.info("Web bez ZIPu — složku s buildem neotevírám.")
    else:
        # Po selhání nahrání se archiv otevře v Organizeru, ať jde nahrát ručně.
        open_output_folder(logger, build_type, output_dir)
    
    if deploy_failed:
        logger.warn("\n⚠️ Build je hotový, nasazení webu se nepovedlo (viz výše).")
    elif upload_failed:
        logger.warn(
            "\n⚠️ Build je hotový, nahrání do App Store Connect se nepovedlo (viz výše). "
            "Archiv je otevřený v Xcode, nahrát jde přes Distribute App."
        )
    else:
        logger.success("\n✅ Proces buildu úspěšně dokončen!")

    # Až za závěrečnou hláškou, aby se součet v logu nemusel hledat mezi symboly a gitem.
    if params.get("_apk_sha256"):
        logger.info(f"SHA-256 APK: {params['_apk_sha256']}")
