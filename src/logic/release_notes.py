# src/logic/release_notes.py
"""
Release notes psané přes Claude Code CLI.

Nástroj sám umí jen syrový výpis `git log` (build_common.update_changelog). Tady
se místo něj zavolá `claude -p`: slash command v projektu
(.claude/commands/release-notes.md) nese pravidla, jak má záznam vypadat — oblasti,
jazyk, odkazy na tikety. Pravidla tak žijí v repu projektu, kde je tým může upravit,
a nástroj zůstává obecný. Když projekt soubor nemá, založí se ze šablony níže.

Command rozbaluje nástroj sám (expand_command) a Claude dostane hotový text, ne
`/release-notes <verze>`. Claude Code jednou změnil číslování argumentů (`$1` z prvního
slova na druhé) a verze se tím ztratila z hlavičky záznamu; takhle na jeho dosazování
nezáleží a fungují i commandy založené dřív s `$1`.

Claude nikdy nesmí zastavit build: při jakémkoli selhání (binárka nenalezena, chyba
CLI, timeout, chybějící hlavička verze) se vrací False a volající použije git log.
"""
import os
import re
import shutil
import subprocess
import threading
from urllib.parse import unquote

from ..constants import (
    ADT_PROJECT_CONFIG_FILENAME,
    RELEASE_NOTES_COMMAND_NAME, RELEASE_NOTES_MODEL, RELEASE_NOTES_EFFORT,
    RELEASE_NOTES_FALLBACK_MODEL, RELEASE_NOTES_TIMEOUT_S,
)
from . import build_session
from .build_session import BuildCancelled

CHANGELOG_FILENAME = "CHANGELOG.md"
COMMAND_DIR = os.path.join(".claude", "commands")

# Commity, které generuje sám nástroj (bump verze, symbols, iOS build...). V changelogu
# se nevypisují, ale označují hranice vydaných verzí: "Version tapygo apk 1.15.20 (243) -prod".
TOOL_COMMIT_PREFIXES_REGEX = r'^(Version|Web Build|Desktop Build|Symbols|Cocoapods|Build) '
_VERSION_COMMIT_RE = re.compile(
    r'^(?:Version|Web Build|Desktop Build|Symbols|Cocoapods|Build)\b.*?(\d+\.\d+\.\d+) \((\d+)\)(?: -(\S+))?'
)
# Env, jehož buildy nejsou vydání: verze, která má v rozsahu jen tyhle tool commity,
# vlastní sekci nedostane a její commity spadnou do následující vydané verze.
_NON_RELEASE_ENVS = {"prerelease"}
COMMAND_FILE = os.path.join(COMMAND_DIR, f"{RELEASE_NOTES_COMMAND_NAME}.md")

# Parametr buildu: funkce z UI, která ukáže dialog s odkazy na tikety k opravě a vrátí
# (REVIEW_CONTINUE | REVIEW_CANCEL, {id Trello karty: klíč Jira}). Volá se z vlákna buildu.
PARAM_REVIEW_TICKETS = "_review_tickets"
REVIEW_CONTINUE = "continue"
REVIEW_CANCEL = "cancel"

# Trello URL v commitu: id karty a volitelný slug ("10169-pokladna-tapy-451").
_TRELLO_URL_RE = re.compile(r'https?://trello\.com/c/([A-Za-z0-9]+)(?:/([^\s)\]>]+))?')
# Odkaz na Trello v záznamu, jak ho píše Claude: [\[Trello 10169\]](https://trello.com/c/iWnkjDdd)
_TRELLO_LINK_RE = re.compile(r'\[\\\[Trello [^\]]*\\\]\]\(https?://trello\.com/c/([A-Za-z0-9]+)[^)]*\)')

# GUI spuštěné z Finderu/Docku má minimální PATH (bez ~/.local/bin ani Homebrew),
# takže `claude` i `git` je potřeba hledat i tady. Bez toho by Claude tiše nikdy
# neběžel a nástroj by vždy spadl na git log.
_EXTRA_BIN_DIRS = [
    os.path.expanduser("~/.local/bin"),
    os.path.expanduser("~/.claude/local"),
    os.path.expanduser("~/.npm-global/bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
]

# Šablona slash commandu. {jira_rule} doplní ensure_release_notes_command() podle
# JIRA_BROWSE_URL a volitelného JIRA_PROJECT_KEYS (čárkami oddělené klíče projektů;
# bez něj se za Jira považuje každý kód KLÍČ-123) v adt_tools_config.env.
COMMAND_TEMPLATE = """---
description: Dopíše lidsky čitelný záznam nové verze do CHANGELOG.md z commitů od poslední aktualizace changelogu
argument-hint: <verze např. 1.15.22+245> [seznam vydaných verzí bez záznamu s rozsahy commitů]
allowed-tools: Read, Grep, Glob, Edit, Bash(git log:*), Bash(git show:*), Bash(git diff:*), Bash(date:*)
---

Připrav release notes pro verzi **$0** do `CHANGELOG.md`.

Celé zadání včetně případného seznamu vydaných verzí bez záznamu:

$ARGUMENTS

Soubor i tento command spravuje build nástroj ADT Flutter Tools (volba „Sepsat přes
Claude" u aktualizace CHANGELOG.md). Pravidla níže patří projektu — upravuj je tady.

## Postup

1. Zjisti rozsah commitů. Changelog generuje i build nástroj, takže hranicí není tag,
   ale poslední commit, který měnil `CHANGELOG.md`:
   `git log -1 --format=%H -- CHANGELOG.md`
2. Rozděl rozsah podle vydaných verzí. Když zadání obsahuje seznam „Vydané verze bez
   záznamu" s rozsahy commitů, použij ho beze změny. Jinak si ho odvoď sám: commity
   build nástroje ve tvaru `Version|Build|Symbols|Cocoapods … X.Y.Z (BUILD) -env`
   označují vydané verze; hranicí verze je její poslední takový commit, commity mezi
   dvěma hranicemi patří novější z nich, verze jen s `-prerelease` buildy vlastní sekci
   nedostane a její commity patří následující vydané verzi. Každá vydaná verze bez
   záznamu dostane **vlastní sekci** s datem svého build commitu; commity za poslední
   hranicí patří verzi **$0**. Verze bez vlastních commitů (opakovaný build) má místo
   odrážek větu „Opakovaný build beze změn v kódu."
3. Vypiš commity každého rozsahu a vynech commity samotného build nástroje:
   `git log <od>..<do> --no-merges --invert-grep --extended-regexp --grep='^(Version|Web Build|Desktop Build|Symbols|Cocoapods|Build) ' --pretty=format:'%h %s%n%b%n---'`
   — čti i tělo commitu, bývá v něm důvod změny a verze, ve které se chyba projevila.
   Pak vypiš i merge commity téhož rozsahu:
   `git log <od>..<do> --merges --pretty=format:'%h %s%n%b%n---'`
   Obsahuje-li zpráva merge commitu odkaz na tiket (Trello nebo Jira URL, klíč Jira), je to
   tiket **celé sloučené větve** — patří ke všem odrážkám, které popisují její commity
   (`git log <hash>^1..<hash>^2 --no-merges --format='%h %s'`), vedle tiketů z commitů
   samotných. Merge commity bez odkazu na tiket ignoruj
4. U commitů, z jejichž předmětu není jasné, co se pro uživatele změnilo (`fix`, `wip`,
   `oprava crashe`, holá URL tiketu nebo Crashlytics), si **přečti diff**:
   `git show <hash> -- lib/ | head -300` (seznam souborů ze `--stat` nestačí, z názvů
   souborů se obsah změny jen hádá). Tiket z takového commitu patří jen k odrážce
   popisující právě tuto změnu — nikdy ho nepřilepuj k jiné odrážce jen proto, že je
   ve stejném releasu
5. Pokud sekce `## [$0]` v `CHANGELOG.md` už existuje (nástroj ji založil jako syrový
   výpis `git log`), přepiš její obsah a rozsah commitů vezmi mezi posledními dvěma
   commity, které `CHANGELOG.md` měnily: `git log -2 --format=%H -- CHANGELOG.md`
6. Přečti si 2–3 nejnovější záznamy v `CHANGELOG.md`. Formát níže má vždy přednost;
   ze starších záznamů přebírej jen názvy oblastí a tón, a to pouze pokud už tento
   formát mají — syrové výpisy commitů (jedna odrážka na commit bez oblastí), které
   dřív generoval nástroj, nenapodobuj
7. Nové záznamy vlož **nad dosavadní nejnovější záznam** (hned pod úvodní text souboru),
   nejnovější verze nahoře
8. Než skončíš, projdi seznam commitů z kroku 3 ještě jednou a ověř, že každý je
   v záznamu zastoupen (vlastní odrážkou, nebo sloučený do jiné), kromě commitů, které
   podle Pravidel do záznamu nepatří; samostatná oprava pádu nesmí zmizet sloučením
9. Projdi v novém záznamu každý odkaz na Trello a k němu celou Trello URL z commitu
   (předmět i tělo). Obsahuje-li její slug klíč Jira (např. `tapy-<číslo>`), uveď místo
   odkazu na Trello tiket Jira podle pravidla v sekci Odkazy na tikety — odkaz na Trello
   smí zůstat jen u karty, jejíž slug klíč Jira nemá

## Formát záznamu

```
## [$0] - RRRR-MM-DD

Jedna věta o zaměření releasu (jen když je změn víc než zhruba osm).

**Oblast:**
- popis změny — [\\[KLÍČ-123\\]](odkaz na tiket)
```

- Hlavička musí být přesně `## [$0] - <datum>`; podle ní build nástroj pozná, že záznam
  pro tuto verzi už existuje, a nepřipíše svůj syrový výpis
- Datum = dnešní den v ISO tvaru `RRRR-MM-DD` (`date +%F`)
- Změny seskupuj podle funkčních oblastí, které už soubor používá — novou oblast zaveď,
  jen když žádná existující nesedí; sekce **Infrastruktura** je pro interní změny
- Změna platná jen pro některý flavor nese jeho jméno v textu odrážky

## Odkazy na tikety

- Hranaté závorky jsou součástí textu odkazu, aby se v náhledu ukázalo `[TAPY-245]`
  a celé bylo klikatelné — proto se v Markdownu escapují: `[\\[TAPY-245\\]](url)`.
  Tvar `[TAPY-245](url)` bez escapovaných závorek nepoužívej
{jira_rule}
- **Trello**: Trello URL z commitu uveď jako ` — [\\[Trello 9804\\]](https://trello.com/c/8VvgZJmD)`
  — text odkazu je číslo karty ze slugu, URL stačí krátká, bez slugu. Když slug karty
  obsahuje klíč Jira (`…-tapy-245`), jde o tutéž věc — uveď jen odkaz na Jira, Trello
  vynech. Trello odkaz tedy zůstává jen u karet bez klíče Jira
- Víc tiketů u jedné odrážky odděluj čárkou; víc odrážek k jednomu tiketu je v pořádku
- URL na Crashlytics ani jiné interní konzole nekopíruj — napiš „pád hlášený
  v Crashlytics" a verzi, ve které se projevil, pokud ji commit uvádí

## Pravidla

- Piš česky s diakritikou, věcně a konkrétně — změny popiš tak, aby jim rozuměl
  i ne-programátor (co se stalo a proč)
- Do záznamu nepiš žádné identifikátory: názvy tříd, metod, widgetů, souborů
  a proměnných, ale ani polí z BE/BO, endpointů API, událostí websocketu nebo klíčů
  konfigurace — kdo je hledá, najde je v commitu nebo tiketu. Popiš je slovy, např.
  „termín nastavený v BO dostane pokladna při přihlášení a při změně hned přes websocket“,
  ne „pole `extended_logging_until` a událost `extendedLoggingChanged`“. Výjimkou jsou
  jen název a verze knihovny při jejím povýšení (presentation_displays 1.1.1)
- Oprava chyby říká, co uživatel viděl a kdy (např. „po přepnutí záložky padala aplikace
  při přesunu účtu"), ne jen co se změnilo v kódu
- Změny bez dopadu na chování aplikace (přejmenování, přesuny a čištění kódu,
  formátování, komentáře, úpravy testů, launch konfigurace) do záznamu nepatří ani
  souhrnně
- Záznam popisuje vydanou verzi aplikace, ne práci na repozitáři. Změny jen ve
  vývojářských nástrojích a postupech (skripty, Makefile, práce s tajnými soubory,
  nastavení editoru, git a zrcadlení repozitáře) do něj nepatří, stejně jako pokyny pro
  vývojáře typu „po stažení změn spusť …“ — ty patří do commitu nebo MR
- `CHANGELOG.md` odchází se zdrojovým kódem i ke klientovi. Nepiš o tom, co se klientovi
  nepředává, ani o interních dokumentech a postupech týmu
- Sekce **Infrastruktura** je pro interní změny s dopadem na vydanou aplikaci, její build
  na CI nebo riziko regrese (CI, závislosti, verze SDK, větší refactoring). U refactoringu
  napiš, kterou část aplikace se vyplatí přetestovat, ne co se v kódu přejmenovalo.
  Nemá-li sekce obsah, vynech ji
- Commity, které mění jen `CHANGELOG.md`, `.claude/commands/release-notes.md` nebo
  `adt_tools_config.env`, do záznamu nepatří — jsou to úpravy release notes samotných
- Řádky `Co-Authored-By` v tělech commitů ignoruj
- **Neměň nic jiného** v souboru (hlavičku, starší záznamy)
- Po dokončení vypiš jen stručné shrnutí, co jsi do záznamu zahrnul
"""

_JIRA_RULE_WITH_URL = """- **Jira**: klíč ve tvaru `TAPY-245` připoj na konec odrážky jako odkaz
  ` — [\\[TAPY-245\\]]({url}/TAPY-245)`. Hledej ho v předmětu i těle commitu, včetně
  Trello slugu (`9804-pokladna-tapy-245` → `TAPY-245`) a Jira URL
  (`selectedIssue=PAY-8` → `PAY-8`). {projects}Zkratky jako `SHA-256` nebo `BSD-3` tikety nejsou
- Klíč Jira hledej v **celém** slugu Trello URL, ať je v předmětu nebo v těle commitu
  a i když je slug dlouhý nebo URL-kódovaný — např.
  `https://trello.com/c/V7ry00aP/9821-pokladna-tapy-238-d3-pro-performance-probl%C3%A9m-s-verz%C3%AD-11519`
  → ` — [\\[TAPY-238\\]]({url}/TAPY-238)`, ne odkaz na Trello"""

_JIRA_PROJECTS_RULE = """Jira projekty jsou jen {keys}; jiný kód ve slugu
  Trello karty (např. `tvsb-635`) Jira není — odkaz veď na Trello, text odkazu je ten
  kód: ` — [\\[TVSB-635\\]](https://trello.com/c/xxdgisLj)`. """

_JIRA_RULE_WITHOUT_URL = """- **Jira**: klíč ve tvaru `PROJEKT-123` uveď na konci odrážky jako prostý text; projekt
  nemá v `adt_tools_config.env` nastavené `JIRA_BROWSE_URL`, takže odkaz není kam vést.
  Zkratky jako `SHA-256` nebo `BSD-3` tikety nejsou"""


def _git_log(range_arg, invert_tool_commits=False):
    """Commity rozsahu od nejstaršího: [(sha, datum, předmět)]. Bez merge commitů."""
    cmd = ['git', '-c', 'core.quotepath=false', 'log', '--no-merges', '--reverse',
           '--format=%H%x09%ad%x09%s', '--date=short']
    if invert_tool_commits:
        cmd += ['--invert-grep', '--extended-regexp', f'--grep={TOOL_COMMIT_PREFIXES_REGEX}']
    cmd.append(range_arg)
    out = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if out.returncode != 0:
        return None
    rows = []
    for line in out.stdout.splitlines():
        if line.count('\t') >= 2:
            sha, date, subject = line.split('\t', 2)
            rows.append((sha, date, subject))
    return rows


def missing_releases(range_arg, existing=None):
    """
    Vydané verze v rozsahu, které dosud nemají záznam — typicky buildy s vypnutým
    changelogem. Každý tool commit s "X.Y.Z (BUILD)" označuje verzi; hranicí verze je
    její poslední tool commit (apk → ipa téže verze), commity mezi dvěma hranicemi
    patří novější z nich. Verze jen s prerelease buildy sekci nedostane.

    `existing` = obsah CHANGELOG.md: verze, která už sekci má (rozsah typicky začíná
    jejím apk buildem a obsahuje ještě její ipa build), se přeskočí a případné commity
    mezi jejími buildy připadnou následující verzi, aby se neztratily.

    Vrací (releases, new_start): releases = [{version, date, range}] od nejstarší,
    new_start = sha, od kterého patří commity nové verzi (None = celý rozsah).
    """
    rows = _git_log(range_arg)
    if not rows:
        return [], None
    groups = {}
    for sha, date, subject in rows:
        m = _VERSION_COMMIT_RE.match(subject)
        if not m:
            continue
        key = f"{m.group(1)}+{m.group(2)}"
        group = groups.setdefault(key, {"version": key, "envs": set()})
        group["sha"], group["date"] = sha, date
        group["envs"].add(m.group(3) or "")
    released = [g for g in groups.values() if g["envs"] - _NON_RELEASE_ENVS]
    order = {sha: i for i, (sha, _, _) in enumerate(rows)}
    released.sort(key=lambda g: order[g["sha"]])

    start = range_arg.split("..")[0] if ".." in range_arg else None
    releases = []
    prev = start
    for g in released:
        if existing and f"## [{g['version']}]" in existing:
            continue
        releases.append({
            "version": g["version"], "date": g["date"],
            "range": f"{prev}..{g['sha']}" if prev else g["sha"],
        })
        prev = g["sha"]
    return releases, prev


def raw_section(version_str, date, range_arg):
    """Sekce changelogu jako výpis předmětů commitů; prázdný rozsah = opakovaný build."""
    rows = _git_log(range_arg, invert_tool_commits=True) or []
    body = "\n".join(f"- {subject}" for _, _, subject in rows) or "Opakovaný build beze změn v kódu."
    return f"## [{version_str}] - {date}\n\n{body}\n\n"


def find_claude():
    """Vrátí cestu k binárce `claude`, nebo None."""
    found = shutil.which("claude")
    if found:
        return found
    for directory in _EXTRA_BIN_DIRS:
        candidate = os.path.join(directory, "claude")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def render_command_template(env_vars):
    """Sestaví obsah slash commandu podle hodnot z adt_tools_config.env."""
    jira_url = (env_vars or {}).get("JIRA_BROWSE_URL", "").strip().rstrip("/")
    keys = [k.strip() for k in (env_vars or {}).get("JIRA_PROJECT_KEYS", "").split(",") if k.strip()]
    projects = _JIRA_PROJECTS_RULE.format(keys=", ".join(f"`{k}`" for k in keys)) if keys else ""
    jira_rule = _JIRA_RULE_WITH_URL.format(url=jira_url, projects=projects) if jira_url else _JIRA_RULE_WITHOUT_URL
    return COMMAND_TEMPLATE.replace("{jira_rule}", jira_rule)


def ensure_release_notes_command(logger, env_vars):
    """
    Zajistí, že projekt má .claude/commands/release-notes.md. Existující soubor se
    nikdy nepřepisuje — je to projektová konfigurace, ne výstup nástroje.
    Vrací True, když soubor existuje (ať už byl, nebo se právě založil).
    """
    if os.path.isfile(COMMAND_FILE):
        return True

    try:
        build_session.track_new_dir(".claude")
        build_session.track_new_dir(COMMAND_DIR)
        build_session.snapshot_file(COMMAND_FILE)
        os.makedirs(COMMAND_DIR, exist_ok=True)
        with open(COMMAND_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(render_command_template(env_vars))
    except Exception as e:
        logger.error(f"Nepodařilo se založit {COMMAND_FILE}: {e}")
        return False

    logger.info(
        f"ℹ️ Založen {COMMAND_FILE} s výchozími pravidly pro release notes. "
        f"Commitne se s buildem — upravte si ho podle projektu."
    )
    if not (env_vars or {}).get("JIRA_BROWSE_URL"):
        logger.warn(
            f"⚠️ V {ADT_PROJECT_CONFIG_FILENAME} chybí JIRA_BROWSE_URL, tikety Jira budou "
            f"v release notes bez odkazu. Po doplnění smažte {COMMAND_FILE}, založí se znovu."
        )
    return True


def changelog_has_section(version_str):
    """True, když CHANGELOG.md obsahuje hlavičku `## [<verze>]`."""
    if not os.path.exists(CHANGELOG_FILENAME):
        return False
    try:
        with open(CHANGELOG_FILENAME, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return False
    return re.search(rf"^## \[{re.escape(version_str)}\]", content, re.MULTILINE) is not None


def expand_command(command_text, arguments):
    """
    Rozbalí slash command na prompt: (text bez frontmatteru, allowed-tools z frontmatteru
    nebo None). `$ARGUMENTS` = celé zadání; `$0`, `$1` i `$ARGUMENTS[0]` = jeho první
    slovo (verze), ať command vznikl před změnou číslování v Claude Code, nebo po ní.
    Bez `$ARGUMENTS` v textu se zadání připojí na konec, jako to dělá Claude Code.
    """
    body = command_text
    allowed_tools = None
    match = re.match(r"---\r?\n(.*?)\r?\n---\r?\n", command_text, re.DOTALL)
    if match:
        body = command_text[match.end():]
        for line in match.group(1).splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "allowed-tools" and value.strip():
                allowed_tools = value.strip()

    version = arguments.split(None, 1)[0] if arguments.strip() else ""
    has_arguments = re.search(r"\$ARGUMENTS(?!\[)", body) is not None
    body = re.sub(r"\$ARGUMENTS\[[01]\]|\$[01](?!\d)", lambda _: version, body)
    body = re.sub(r"\$ARGUMENTS(?!\[)", lambda _: arguments, body)
    if not has_arguments:
        body = body.rstrip("\n") + f"\n\nARGUMENTS: {arguments}\n"
    return body.lstrip("\n"), allowed_tools


def write_release_notes_with_claude(logger, version_str, env_vars, releases=None, new_range=None,
                                    review_tickets=None):
    """
    Nechá Claude dopsat záznam verze do CHANGELOG.md — a před něj sekce pro vydané
    verze bez záznamu (`releases` z missing_releases(), `new_range` = rozsah commitů
    nové verze). `review_tickets` = dialog z UI pro opravu odkazů na tikety
    (viz PARAM_REVIEW_TICKETS), bez něj se problémy jen vypíšou. Vrací True jen tehdy,
    když po doběhnutí jsou v souboru hlavičky všech očekávaných verzí; všechno ostatní
    je False a volající má použít výpis git log.
    """
    env_vars = env_vars or {}
    releases = releases or []
    claude = find_claude()
    if not claude:
        logger.warn("⚠️ Binárka `claude` nenalezena (PATH ani ~/.local/bin, Homebrew). Release notes přes Claude se přeskakují.")
        return False

    if not ensure_release_notes_command(logger, env_vars):
        return False

    model = env_vars.get("RELEASE_NOTES_MODEL", RELEASE_NOTES_MODEL)
    effort = env_vars.get("RELEASE_NOTES_EFFORT", RELEASE_NOTES_EFFORT)
    fallback_model = env_vars.get("RELEASE_NOTES_FALLBACK_MODEL", RELEASE_NOTES_FALLBACK_MODEL)

    try:
        with open(COMMAND_FILE, "r", encoding="utf-8") as f:
            command_text = f.read()
    except Exception as e:
        logger.warn(f"⚠️ Nepodařilo se přečíst {COMMAND_FILE}: {e}. Použije se výpis git log.")
        return False

    prompt = version_str
    expected = [version_str]
    if releases:
        prompt += ("\n\nVydané verze bez záznamu v CHANGELOG.md — každá dostane vlastní sekci, "
                   "nejstarší vespod, nad nimi teprve " + version_str + ":\n")
        for r in releases:
            prompt += f"- {r['version']} ({r['date']}): commity `{r['range']}`\n"
        expected = [r["version"] for r in releases] + [version_str]
    if new_range:
        prompt += f"\nCommity verze {version_str}: `{new_range}`."
    if releases and not (_git_log(new_range or "HEAD", invert_tool_commits=True) or []):
        prompt += f"\nPro {version_str} žádné nové commity nejsou, její sekci nepiš."
        expected = [r["version"] for r in releases]

    prompt, allowed_tools = expand_command(command_text, prompt)
    command = [
        claude, "-p", prompt,
        "--model", model,
        "--effort", effort,
        "--permission-mode", "acceptEdits",
    ]
    if allowed_tools:
        command += ["--allowedTools", allowed_tools]
    if fallback_model:
        command += ["--fallback-model", fallback_model]

    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([os.path.dirname(claude)] + _EXTRA_BIN_DIRS + [env.get("PATH", "")])

    logger.header(f"--- Release notes přes Claude ({model}, effort {effort}) ---")
    shown = [claude, "-p", f"<{COMMAND_FILE} pro {version_str}>"] + command[3:]
    logger.info(f"🔧 Spouštím: {' '.join(shown)}")

    ret_code, output = _run_streaming(command, logger, env, RELEASE_NOTES_TIMEOUT_S)

    if ret_code is None:
        logger.warn(f"⚠️ Claude nedoběhl do {RELEASE_NOTES_TIMEOUT_S // 60} minut a byl ukončen. Použije se výpis git log.")
        return False
    if ret_code != 0:
        tail = output.strip().splitlines()[-5:]
        logger.warn("⚠️ Claude skončil chybou, použije se výpis git log. Konec výstupu:")
        for line in tail:
            logger.warn(f"   {line}")
        logger.warn(
            f"   Pokud hlásí neznámý model, alias '{model}' už neexistuje — změňte RELEASE_NOTES_MODEL "
            f"v {ADT_PROJECT_CONFIG_FILENAME}, nebo výchozí hodnotu v nástroji (src/constants.py)."
        )
        return False
    missing = [v for v in expected if not changelog_has_section(v)]
    if missing:
        logger.warn(f"⚠️ Claude doběhl, ale v {CHANGELOG_FILENAME} chybí hlavička `## [{missing[0]}]`. Použije se výpis git log.")
        return False

    ranges = [r["range"] for r in releases] + ([new_range] if new_range else [])
    _check_ticket_links(logger, env_vars, expected, ranges, review_tickets)

    logger.success(f"✅ Release notes pro [{'], ['.join(expected)}] napsal Claude ({model}).")
    return True


def _check_ticket_links(logger, env_vars, versions, ranges, review_tickets):
    """
    Pojistka za pravidla slash commandu o odkazech na tikety, která Claude občas
    přehlédne. Mění a kontroluje jen sekce `versions`, a jen při nastaveném
    JIRA_BROWSE_URL i JIRA_PROJECT_KEYS — bez seznamu projektů by se za klíč Jira
    dalo považovat i obyčejné slovo s číslem ze slugu (`verze-11519`).

    1. Odkaz na Trello kartu, jejíž slug v commitu nese klíč Jira
       (`10169-pokladna-tapy-451`), nahradí odkazem na Jira.
    2. Co nejde opravit samo (karta bez slugu, text odkazu nesedí s URL, tiket mimo
       commity verze), vypíše a s `review_tickets` (dialog z UI) nabídne opravu, než
       build pokračuje. Klíče Jira zadané v dialogu doplní místo odkazů na Trello.

    Build zastaví jen volba „Zrušit build“ v dialogu (BuildCancelled); jakákoli
    chyba kontroly jen zaloguje varování.
    """
    jira_url = env_vars.get("JIRA_BROWSE_URL", "").strip().rstrip("/")
    keys = [k.strip().lower() for k in env_vars.get("JIRA_PROJECT_KEYS", "").split(",") if k.strip()]
    if not jira_url or not keys or not ranges:
        return
    try:
        messages = _commit_messages(ranges)
        slugs = _trello_slugs(messages)
        content = _read_changelog()
        new_content, replaced = replace_trello_links_in_sections(content, versions, slugs, jira_url, keys)
        if replaced:
            _write_changelog(new_content)
            for card_url, key in replaced:
                logger.info(f"🔗 Odkaz na Trello {card_url} nahrazen {key} — slug karty v commitu nese klíč Jira.")
        problems = find_ticket_problems(new_content, versions, messages, slugs, jira_url, keys)
    except Exception as e:
        logger.warn(f"⚠️ Kontrola odkazů na tikety selhala, záznam zůstává, jak ho napsal Claude: {e}")
        return
    if not problems["cards"] and not problems["findings"]:
        return

    _log_ticket_problems(logger, problems)
    if not review_tickets:
        return
    result, card_keys = review_tickets(problems)
    if result == REVIEW_CANCEL:
        raise BuildCancelled()
    if not card_keys:
        return
    try:
        # Soubor se mohl mezitím změnit v editoru — klíče se doplní do aktuálního stavu.
        content, replaced = apply_jira_keys(_read_changelog(), versions, card_keys, jira_url)
        _write_changelog(content)
        for card_url, key in replaced:
            logger.info(f"🔗 Odkaz na Trello {card_url} nahrazen {key} (zadáno v dialogu).")
    except Exception as e:
        logger.warn(f"⚠️ Klíče Jira z dialogu se nepodařilo doplnit: {e}")


def find_ticket_problems(content, versions, messages, slugs, jira_url, keys):
    """
    Odkazy na tikety v sekcích `versions`, které je dobré opravit ručně:
    - cards: odkazy na Trello kartu, ke které v commitech není slug, takže nejde poznat,
      jestli má tiket Jira — [{card_id, url, line, bullet, in_commits}]
    - findings: odkaz na Jira s jiným klíčem v textu a v URL, klíč Jira, který v žádném
      commitu verze není — [{line, text}]
    `messages` = zprávy commitů verze, `slugs` = _trello_slugs(messages).
    Řádky se počítají od 1 v celém souboru.
    """
    problems = {"cards": [], "findings": [], "path": os.path.abspath(CHANGELOG_FILENAME), "keys": keys}
    bounds = _section_bounds(content, versions)
    if not bounds:
        return problems
    start, end = bounds
    commit_keys = {f"{m.group(1)}-{m.group(2)}" for m in _key_re(keys).finditer(unquote(messages).lower())}
    first_line = content.count("\n", 0, start) + 1
    jira_link_re = re.compile(rf"\[\\\[([A-Za-z][A-Za-z0-9]*-\d+)\\\]\]\({re.escape(jira_url)}/([^)\s]+)\)")

    for offset, line in enumerate(content[start:end].splitlines()):
        line_no = first_line + offset
        bullet = re.sub(r"\s+—\s+\[\\\[.*$", "", line).lstrip("- ").strip()
        for m in _TRELLO_LINK_RE.finditer(line):
            card_id = m.group(1)
            if not slugs.get(card_id):
                problems["cards"].append({
                    "card_id": card_id, "url": f"https://trello.com/c/{card_id}",
                    "line": line_no, "bullet": bullet, "in_commits": card_id in slugs,
                })
        for m in jira_link_re.finditer(line):
            text_key, url_key = m.group(1).upper(), m.group(2).upper()
            if text_key != url_key:
                problems["findings"].append({"line": line_no, "text": f"odkaz [{text_key}] vede na {url_key}"})
            elif text_key.lower() not in commit_keys and text_key.split("-")[0].lower() in keys:
                problems["findings"].append({"line": line_no, "text": f"{text_key} není v žádném commitu verze"})
    return problems


def replace_trello_links_in_sections(content, versions, slugs, jira_url, keys):
    """
    V sekcích `versions` nahradí odkazy `[\\[Trello …\\]](https://trello.com/c/<id>)`,
    jejichž karta má v `slugs` (id → slugy z commitů) klíč některého z projektů `keys`.
    Vrací (nový obsah, [(url karty, klíč)]).
    """
    key_re = _key_re(keys)

    def _key_for_card(card_id):
        for slug in slugs.get(card_id, ()):
            found = key_re.search(slug)
            if found:
                return f"{found.group(1).upper()}-{found.group(2)}"
        return None

    return _rewrite_trello_links(content, versions, _key_for_card, jira_url)


def apply_jira_keys(content, versions, card_keys, jira_url):
    """Odkazy na Trello karty z `card_keys` (id karty → klíč Jira) v sekcích `versions` nahradí odkazem na Jira."""
    return _rewrite_trello_links(content, versions, card_keys.get, jira_url)


def _rewrite_trello_links(content, versions, key_for_card, jira_url):
    """Společná náhrada odkazů na Trello odkazem na Jira; `key_for_card(id)` vrací klíč, nebo None."""
    bounds = _section_bounds(content, versions)
    if not bounds:
        return content, []
    start, end = bounds
    replaced = []

    def _jira_link(match):
        key = key_for_card(match.group(1))
        if not key:
            return match.group(0)
        replaced.append((f"https://trello.com/c/{match.group(1)}", key))
        return f"[\\[{key}\\]]({jira_url}/{key})"

    section = _TRELLO_LINK_RE.sub(_jira_link, content[start:end])
    # Odrážka mohla mít Jira odkaz už vedle Trello odkazu — po náhradě by byl dvakrát.
    section = re.sub(r"(\[\\\[[A-Z]+-\d+\\\]\]\([^)]+\))(?:, \1)+", r"\1", section)
    return content[:start] + section + content[end:], replaced


def _section_bounds(content, versions):
    """(začátek, konec) souvislého bloku sekcí `versions` v obsahu changelogu, nebo None."""
    starts = [m.start() for v in versions
              for m in [re.search(rf"^## \[{re.escape(v)}\]", content, re.MULTILINE)] if m]
    if not starts:
        return None
    start = min(starts)
    # Konec = první hlavička za začátkem, která nepatří mezi nově zapsané verze.
    end = len(content)
    for m in re.finditer(r"^## \[([^\]]+)\]", content[start:], re.MULTILINE):
        if m.group(1) not in versions:
            end = start + m.start()
            break
    return start, end


def _key_re(keys):
    """Klíč Jira projektů `keys` v textu malými písmeny (`tapy-451`), i uvnitř slugu."""
    return re.compile(rf"(?<![a-z0-9])({'|'.join(re.escape(k) for k in keys)})-(\d+)(?!\d)")


def _log_ticket_problems(logger, problems):
    logger.header("--- Odkazy na tikety k opravě ---")
    for card in problems["cards"]:
        reason = "nemá v commitech slug, nejde poznat klíč Jira" if card["in_commits"] else "není v žádném commitu verze"
        logger.warn(f"   ⚠️ Řádek {card['line']}: Trello karta {card['url']} {reason}")
    for finding in problems["findings"]:
        logger.warn(f"   ⚠️ Řádek {finding['line']}: {finding['text']}")


def _commit_messages(ranges):
    """Celé zprávy commitů rozsahů včetně merge commitů, za sebou."""
    texts = []
    for range_arg in ranges:
        out = subprocess.run(
            ['git', '-c', 'core.quotepath=false', 'log', '--format=%B', range_arg],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
        )
        if out.returncode == 0:
            texts.append(out.stdout)
    return "\n".join(texts)


def _trello_slugs(messages):
    """Id Trello karty → množina slugů (malými písmeny, dekódovaných); karta bez slugu má prázdnou množinu."""
    slugs = {}
    for m in _TRELLO_URL_RE.finditer(messages):
        card_slugs = slugs.setdefault(m.group(1), set())
        if m.group(2):
            card_slugs.add(unquote(m.group(2)).lower())
    return slugs


def _read_changelog():
    with open(CHANGELOG_FILENAME, "r", encoding="utf-8") as f:
        return f.read()


def _write_changelog(content):
    with open(CHANGELOG_FILENAME, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def _run_streaming(command, logger, env, timeout_s):
    """
    Spustí příkaz, výstup průběžně posílá do loggeru. Vrací (returncode, výstup);
    returncode je None, když proces skončil na timeout.
    Vlastní implementace místo execute_command kvůli env, timeoutu a stdin=DEVNULL —
    `claude -p` by jinak čekal na vstup z roury.
    """
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

    session = build_session.current()
    if session:
        session.check()

    try:
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            startupinfo=startupinfo, env=env,
            **(session.popen_kwargs() if session else {}),
        )
    except FileNotFoundError:
        logger.error(f"PŘÍKAZ NENALEZEN: {command[0]}")
        return -1, ""
    except Exception as e:
        logger.error(f"CHYBA PŘI SPUŠTĚNÍ: {e}")
        return -1, str(e)

    timed_out = threading.Event()

    def _kill():
        timed_out.set()
        process.kill()

    watchdog = threading.Timer(timeout_s, _kill)
    watchdog.start()
    if session:
        session.register_process(process)

    output_lines = []
    try:
        for line in iter(process.stdout.readline, ""):
            logger.raw(line)
            output_lines.append(line)
        process.stdout.close()
        process.wait()
    finally:
        watchdog.cancel()
        if session:
            session.unregister_process(process)

    # Přerušený build: Claude mohl CHANGELOG.md rozepsat, vrátí ho rollback buildu.
    if session:
        session.check()

    if timed_out.is_set():
        return None, "".join(output_lines)
    return process.returncode, "".join(output_lines)
