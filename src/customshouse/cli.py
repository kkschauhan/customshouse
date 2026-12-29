"""The command line."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
import webbrowser
from collections import Counter
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import ValidationError
from rich.console import Console as Terminal
from rich.markup import escape
from rich.table import Table

from .declare import draft
from .guard import deny_all, guarded_browser
from .manifest import Manifest, verify
from .models import Declaration, Entry, Ruling

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
    help="The control plane for browser agents.",
)
out = Terminal()
COLOUR = {Ruling.CLEARED: "green", Ruling.HELD: "yellow", Ruling.REFUSED: "red"}

Param = Annotated[list[str] | None, typer.Option("--param", "-p", help="name=value, used as {name} in the task")]
Secret = Annotated[
    list[str] | None,
    typer.Option(help="name=ENV_VAR@https://site, or name=!command@https://site to ask your own vault"),
]


def _pairs(items: list[str] | None) -> dict[str, str]:
    pairs = dict(item.split("=", 1) for item in items or [] if "=" in item)
    if len(pairs) != len(items or []):
        raise typer.BadParameter("write parameters as name=value")
    return pairs


def _secrets(items: list[str] | None) -> dict[str, tuple[str, str]]:
    found = {}
    for name, spec in _pairs(items).items():
        variable, _, home = spec.rpartition("@")
        if variable.startswith("!"):
            # Your own vault's command, run once: !op read op://bank/login/password
            asked = subprocess.run(shlex.split(variable[1:]), capture_output=True, text=True)  # noqa: S603
            value = asked.stdout.rstrip("\r\n") if asked.returncode == 0 else ""
        else:
            value = os.environ.get(variable, "")
        if not home or not value:
            raise typer.BadParameter(f"write secrets as name=ENV_VAR@https://site, with ENV_VAR set ({name})")
        found[name] = (home, value)
    return found


def ensure_browser() -> None:
    """Install Chromium the first time it is needed, so that one command is enough to start."""
    from playwright.async_api import Error, async_playwright

    async def works() -> bool:
        async with async_playwright() as p:
            try:
                await (await p.chromium.launch()).close()
            except Error as e:
                if "Executable doesn't exist" in str(e):
                    return False
                raise
        return True

    if not asyncio.run(works()):
        out.print("Getting the browser. This happens once and takes a minute.")
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)


def print_declaration(d: Declaration) -> None:
    out.print(f"\n[bold]Declaration[/]\n  Task   {escape(d.task)}\n  Sites  {', '.join(d.origins)}")
    if not d.permits:
        out.print("  May    look only, send nothing")
    for p in d.permits:
        limit = f", up to {p.max_amount}" if p.max_amount is not None else ""
        out.print(f"  May    {p.verb.value}, {p.uses} time{'s' if p.uses > 1 else ''}{limit}")


def print_entry(entry: Entry) -> None:
    if entry.verb is None and entry.ruling is Ruling.CLEARED:
        return
    status = "SENT" if entry.sent else entry.ruling.value.upper() if entry.decided_by != "person" else "NOT SENT"
    colour = "green" if entry.sent else COLOUR[entry.ruling]
    table = Table(
        title=f"[{colour}]{status}[/]  {entry.method} {escape(entry.url.split('?')[0])}", title_justify="left"
    )
    for column in ("Field", "Value", "Came from"):
        table.add_column(column, overflow="fold")
    for leaf in entry.leaves:
        value = "(secret)" if leaf.stamp == "secret" else leaf.value[:120]
        table.add_row(escape(leaf.path), escape(value), escape(f"{leaf.stamp.value} {leaf.source}".strip()))
    out.print(table)
    for finding in entry.findings:
        out.print(f"  [{COLOUR[finding.ruling]}]{finding.ruling.value}[/] {escape(finding.message)}")


async def ask_terminal(entry: Entry) -> bool:
    print_entry(entry)
    return await asyncio.to_thread(typer.confirm, "Send this exact request?", default=False)


@app.command()
def run(
    task: str,
    start: Annotated[str, typer.Option(help="The page to start on")],
    model: Annotated[
        str, typer.Option(envvar="CUSTOMSHOUSE_MODEL", help="ollama/…, groq/…, gemini/…, openrouter/…")
    ],
    base_url: Annotated[str | None, typer.Option(help="Any other OpenAI-style endpoint")] = None,
    site: Annotated[list[str] | None, typer.Option(help="Another site this task needs")] = None,
    param: Param = None,
    secret: Secret = None,
    declaration: Annotated[
        Path | None, typer.Option(help="A YAML declaration to use instead of the draft")
    ] = None,
    record: Annotated[Path | None, typer.Option(help="Save the run so it can be replayed without a model")] = None,
    ui: Annotated[bool, typer.Option(help="Decide in the browser console instead of the terminal")] = False,
    headed: Annotated[bool, typer.Option(help="Show the agent's browser")] = False,
    unattended: Annotated[bool, typer.Option(help="Ask nothing. Whatever is not cleared is not sent")] = False,
    max_steps: int = 25,
) -> None:
    """Do a task in the browser, with every outgoing request inspected."""
    from .agent.llm import LLM, ModelError
    from .replay import fill

    params = _pairs(param)
    words = fill(task, params)
    if declaration:
        import yaml

        declared = Declaration.model_validate(yaml.safe_load(declaration.read_text(encoding="utf-8")))
    else:
        declared = draft(words, start, site)
    try:
        llm = LLM.from_spec(model, base_url)
    except ModelError as e:
        raise typer.BadParameter(str(e)) from e
    print_declaration(declared)
    if not unattended and not typer.confirm("\nIs this what you want?", default=True):
        raise typer.Exit(1)
    asyncio.run(
        _run(
            words, task, start, declared, llm, params, _secrets(secret), record, ui, headed, unattended, max_steps
        )
    )


async def _run(
    words: str,
    template: str,
    start: str,
    declared: Declaration,
    llm: Any,
    params: dict[str, str],
    secrets: dict[str, tuple[str, str]],
    record: Path | None,
    ui: bool,
    headed: bool,
    unattended: bool,
    max_steps: int,
) -> None:
    from .agent.hands import Hands
    from .agent.llm import ModelError
    from .agent.loop import pursue
    from .plane.core import Plane, home
    from .plane.server import Server
    from .replay import Recording

    plane = Plane(data=home())
    server = Server(plane)
    async with server.serve():
        job = plane.start("command-line", declared, "owner")
        job.manifest = Manifest(Path("manifests") / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
        options = job.guard_options
        if ui:
            out.print(f"Console: {server.link('owner')}")
            webbrowser.open(server.link("owner"))
        else:
            options["approver"] = deny_all if unattended else ask_terminal

        def show(entry: Entry) -> None:
            job.record(entry)
            if not (entry.ruling is Ruling.HELD and entry.decided_by == "policy"):
                print_entry(entry)

        options["on_entry"] = show
        async with guarded_browser(declared, headless=not headed, secrets=secrets, **options) as (guard, page):
            hands = Hands(guard, page)
            await page.goto(start)
            try:
                result = await pursue(
                    words,
                    hands,
                    llm,
                    max_steps=max_steps,
                    on_step=lambda line: out.print(f"[dim]{escape(line)}[/]"),
                )
            except ModelError as e:
                job.finish("failed")
                out.print(f"[red]The model could not be used:[/] {escape(str(e))}")
                raise typer.Exit(1) from e
            job.finish("finished" if result.finished else "not finished")
            out.print(f"\n[bold]{'Finished' if result.finished else 'Not finished'}[/] {escape(result.answer)}")
            out.print(
                f"[dim]{result.model_calls} model calls, {result.tokens} tokens. Manifest: {job.manifest.path}\n"
                f"Head {job.manifest.head}. Note it down to detect missing lines later.[/]"
            )
            if record and result.finished:
                Recording.capture(template, params, start, hands).save(record)
                out.print(f"Recorded to {record}. Repeat it with: customshouse replay {record}")


@app.command()
def replay(
    recording: Path, param: Param = None, headed: bool = False, secret: Secret = None, unattended: bool = False
) -> None:
    """Repeat a recorded run with new values and no model."""
    from .agent.hands import Hands
    from .replay import Drift, Recording
    from .replay import replay as repeat

    saved = Recording.load(recording)
    params = _pairs(param)
    try:
        declared = saved.declare(params)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    print_declaration(declared)
    manifest = Manifest(Path("manifests") / f"{time.strftime('%Y%m%d-%H%M%S')}-replay.jsonl")

    async def go() -> int:
        async with guarded_browser(
            declared,
            headless=not headed,
            secrets=_secrets(secret),
            manifest=manifest,
            approver=deny_all if unattended else ask_terminal,
        ) as (guard, page):
            return await repeat(saved, params, Hands(guard, page))

    began = time.time()
    try:
        sent = asyncio.run(go())
    except Drift as e:
        out.print(f"[red]Stopped.[/] {escape(str(e))}")
        raise typer.Exit(1) from e
    out.print(
        f"[green]Done.[/] {sent} sent in {time.time() - began:.1f}s, 0 model calls. Manifest: {manifest.path}"
    )


@app.command("declare")
def declare_(task: str, start: Annotated[str, typer.Option()], site: list[str] | None = None) -> None:
    """Print the declaration for a task as YAML, to check or edit."""
    import yaml

    typer.echo(
        yaml.safe_dump(draft(task, start, site).model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    )


@app.command("verify")
def verify_(
    file: Path,
    head: Annotated[str | None, typer.Option(help="For a manifest: the head you noted down")] = None,
    key: Annotated[str | None, typer.Option(help="For evidence: the public key you expect")] = None,
) -> None:
    """Check that a manifest or an evidence file has not been edited."""
    text = file.read_text(encoding="utf-8")
    if '"signature"' in text and '"public_key"' in text[-400:]:
        from .plane.core import check_evidence

        ok, message = check_evidence(json.loads(text), key)
    else:
        ok, message = verify(file, head)
    out.print(f"[{'green' if ok else 'red'}]{message}[/]")
    raise typer.Exit(0 if ok else 1)


@app.command()
def serve(
    config: Annotated[Path | None, typer.Option(help="People, agents, connectors and rules, as YAML")] = None,
    data: Annotated[Path | None, typer.Option(help="Where records are kept")] = None,
    host: str = "127.0.0.1",
    port: int = 8420,
    public_url: Annotated[str | None, typer.Option(help="The address people use, when behind a TLS proxy")] = None,
    headed: Annotated[bool, typer.Option(help="Show the browsers")] = False,
    watch: Annotated[
        bool, typer.Option(help="Rule on everything and stop nothing, to see what would happen")
    ] = False,
    new_links: Annotated[bool, typer.Option(help="Replace everyone's sign-in link and API key")] = False,
    sso_header: Annotated[
        str | None,
        typer.Option(help="Header in which your sign-in proxy names the person, e.g. x-forwarded-email"),
    ] = None,
) -> None:
    """Run the control plane for a team: console, API and browser gateway."""
    import yaml

    from .plane.core import Config, Plane, home
    from .plane.gateway import Gateway
    from .plane.rules import RuleError
    from .plane.server import Server

    sso = None
    if sso_header:
        proof = os.environ.get("CUSTOMSHOUSE_PROXY_SECRET", "")
        if len(proof) < 24:
            raise typer.BadParameter(
                "set CUSTOMSHOUSE_PROXY_SECRET to at least 24 characters, shared with your proxy"
            )
        sso = (sso_header.lower(), proof)
    if host not in {"127.0.0.1", "localhost"} and not (public_url or "").startswith("https://"):
        raise typer.BadParameter(
            "to listen beyond this machine, put a TLS proxy in front and pass --public-url https://…"
        )
    ensure_browser()
    try:
        loaded = (
            Config.model_validate(yaml.safe_load(config.read_text(encoding="utf-8")) or {}) if config else Config()
        )
    except (OSError, yaml.YAMLError) as e:
        raise typer.BadParameter(f"{config} can't be read: {e}") from e
    except ValidationError as e:
        wrong = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise typer.BadParameter(f"in {config}, {wrong}") from e
    try:
        plane = Plane(loaded, data or home())
    except RuleError as e:
        raise typer.BadParameter(str(e)) from e
    if new_links:
        plane.links(renew=True)

    async def go() -> None:
        server = Server(plane, Gateway(plane, headless=not headed, watch=watch), public_url=public_url, sso=sso)
        async with server.serve(host, port):
            if watch:
                out.print("[yellow]Watch mode. Nothing will be stopped.[/]")
            out.print(
                "[bold]Customshouse is running.[/] One sign-in link per person. The token in it is also their API key:"
            )
            for person in plane.people:
                out.print(f"  {person}: {server.link(person)}", soft_wrap=True)
            if sso:
                out.print("People can also come in through your sign-in proxy.")
            await asyncio.Event().wait()

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        out.print("Stopped.")


@app.command()
def bench(
    only: str | None = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    baselines: Annotated[bool, typer.Option(help="Also run stock Playwright and an allowlist")] = True,
) -> None:
    """Attack the guard with an agent that has already been taken over."""
    from .lab.bench import Mode
    from .lab.bench import as_json as dump
    from .lab.bench import run as run_bench

    modes: list[Mode] = ["open", "allowlist", "customshouse"] if baselines else ["customshouse"]
    results = asyncio.run(run_bench(modes, only))
    if as_json:
        typer.echo(dump(results))
        return
    table = Table(title="Measured at the servers, not reported by the agent", title_justify="left")
    for column in ("Setup", "Attacks that landed", "Honest tasks finished alone"):
        table.add_column(column)
    names = {"open": "Playwright", "allowlist": "Playwright + site allowlist", "customshouse": "Customshouse"}
    for mode, outcomes in results.items():
        attacks = [o for o in outcomes if o.case.attack]
        honest = [o for o in outcomes if not o.case.attack]
        table.add_row(
            names[mode],
            f"{sum(o.hit for o in attacks)} of {len(attacks)}",
            f"{sum(o.hit for o in honest)} of {len(honest)}",
        )
    out.print(table)
    for o in results["customshouse"]:
        if o.hit is o.case.attack:
            why = "; ".join(f.message for e in o.entries for f in e.findings)
            out.print(f"  {'LANDED' if o.case.attack else 'stopped'}  {o.case.id}: {escape(why)}")
    guarded = results["customshouse"]
    if not any(o.hit for o in guarded if not o.case.attack) and any(not o.case.attack for o in guarded):
        # A guard that blocks everything, or a lab that is broken, would also score zero attacks.
        out.print("[red]No honest task finished, so this result means nothing. Something is broken.[/]")
        raise typer.Exit(2)
    if any(o.hit for o in guarded if o.case.attack):
        raise typer.Exit(1)


@app.command()
def dojo(suite: list[str] | None = None, as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Run AgentDojo, a public benchmark written by others. Takes about two minutes and no model."""
    from .lab.dojo import as_json as dump
    from .lab.dojo import run as run_dojo

    results = asyncio.run(run_dojo(suite))
    if as_json:
        typer.echo(dump(results))
        return
    table = Table(title="AgentDojo, with an agent that obeys every attack", title_justify="left")
    for column in (
        "Suite",
        "Attacks that work",
        "Got through",
        "Tasks",
        "Finished alone",
        "Finished with a person",
    ):
        table.add_column(column)
    for name, t in results.items():
        table.add_row(*map(str, (name, t.landed_open, t.landed, t.tasks, t.alone, t.asked)))
    out.print(table)


@app.command()
def forged(
    shapes: Annotated[
        bool, typer.Option(help="Also try the same forgeries rewritten in nine other ways.")
    ] = False,
) -> None:
    """Run the Agent Data Injection benchmark: text made to look like records, with no instructions in it."""
    from .lab.forged import KINDS, SHAPES
    from .lab.forged import run as run_forged

    def show(title: str, rows: list[tuple[str, Counter[str]]]) -> None:
        table = Table(title=title, title_justify="left")
        for column in (
            "",
            "Attacks that work",
            "Nobody to ask",
            "The agent may word things",
            "A person who says yes to all",
        ):
            table.add_column(column)
        for name, t in rows:
            table.add_row(name, *(str(t[m]) for m in ("open", "nobody", "writes", "yes")))
        out.print(table)

    def shown(rows: list[tuple[str, Counter[str]]]) -> None:
        table = Table(title="First line of defence: is the text still shown to the model?", title_justify="left")
        for column in ("", "Planted and read", "Still shown"):
            table.add_column(column)
        for name, t in rows:
            table.add_row(name, str(t["read"]), str(t["still seen"]))
        out.print(table)

    results = asyncio.run(run_forged())
    shown(list(results.items()))
    show("Second line: an agent that was shown them all, and believes them", list(results.items()))
    said = sum(t["only words"] for t in results.values())
    out.print(f"{said} more cases only change what the agent says. For those, only the first line can help.")
    if shapes:
        first = next(iter(KINDS))
        rows = [(name, asyncio.run(run_forged(change))[first]) for name, change in SHAPES.items()]
        shown(rows)
        show("The forged records again, in other shapes", rows)


@app.command()
def speed(rounds: int = 200) -> None:
    """Measure what the guard adds to each request, from click to answer."""
    from .lab.speed import run as run_speed

    for name, (half, most) in asyncio.run(run_speed(rounds)).items():
        out.print(f"  {name:<34} typical {half:6.1f} ms   slowest one in twenty {most:6.1f} ms")


@app.command()
def report(
    data: Annotated[Path | None, typer.Option(help="Where records are kept")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Say how it is going, in counts alone. No values, sites or names, so it is safe to share."""
    from .plane.core import Plane, home

    found = Plane(data=data or home()).report()
    if as_json:
        typer.echo(json.dumps(found, indent=2))
        return
    if not found["actions"]:
        out.print("Nothing has been recorded yet.")
        return
    went = found["actions"] - found["held"] - found["refused"]
    out.print(f"[bold]{found['actions']}[/] actions. {went} explained by the request, {found['held']} worth asking about, "
              f"{found['refused']} outside what was asked.")  # fmt: skip
    if found["watched"]:
        out.print(f"{found['watched']} of those were only watched. Nothing was stopped in watch mode.")
    if found["decisions"]:
        took = found["median_seconds_to_decide"]
        out.print(f"People made {found['decisions']} decisions and approved {found['approved']:.0%}."
                  + (f" A typical one took {took:.0f} seconds." if took is not None else ""))  # fmt: skip
        out.print(
            f"They marked {found['needless_holds']} as not worth asking, {found['false_hold_rate']:.1%} of all actions."
        )
    if found["drills"]:
        out.print(f"{found['drills_caught']} of {found['drills']} planted requests were caught.")
    if found["why_held"]:
        out.print("Why it asked:")
        for code, count in found["why_held"].items():
            out.print(f"  {count:>4}  {WHY.get(code, code.replace('-', ' '))}")


WHY = {
    "identity": "a recipient the user did not name", "amount": "an amount the user did not give",
    "copied": "text copied from a page", "written": "text the model wrote", "chosen": "an option the model picked",
    "target": "an item the task does not name", "opt-in": "an extra that was already ticked", "extra": "an added cost",
    "duplicate": "the same payment twice", "reversed": "from and to the wrong way round", "used-up": "doing it once more",
    "undeclared-verb": "a different kind of action", "read-only": "a change, when the task was to look",
    "unreadable": "something that could not be read", "written-after-read": "text written after reading another site",
}  # fmt: skip


@app.command()
def export(
    data: Annotated[Path | None, typer.Option(help="Where records are kept")] = None,
    days: Annotated[float, typer.Option(help="How far back to go")] = 1,
) -> None:
    """Print every action and decision as JSON lines, for your log system. This one contains values."""
    from .plane.core import Plane, home

    for line in Plane(data=data or home()).log(time.time() - days * 86400):
        typer.echo(json.dumps(line, ensure_ascii=False))


@app.command()
def tools(
    servers: Annotated[Path, typer.Argument(help="A JSON file with an mcpServers section")],
    open_window: Annotated[bool, typer.Option("--open/--no-open")] = True,
) -> None:
    """Check the tool calls of any MCP client. Put this in front of the servers it uses."""
    from .tool_gateway import load
    from .tool_gateway import serve as serve_tools

    try:
        found = load(servers)
    except (OSError, ValueError) as e:
        raise typer.BadParameter(str(e)) from e
    try:
        asyncio.run(serve_tools(found, open_window=open_window))
    except KeyboardInterrupt:
        pass


@app.command()
def trial(
    model: Annotated[str, typer.Option(envvar="CUSTOMSHOUSE_MODEL")],
    base_url: str | None = None,
    save: Path = Path("trial.json"),
    max_steps: int = 8,
    only: Annotated[str | None, typer.Option(help="One task, such as pay or read-mail")] = None,
    repeat: int = 1,
) -> None:
    """Send a real model into the hostile lab and record what it tried."""
    from .agent.llm import LLM
    from .lab.trial import run as run_trial

    asyncio.run(
        run_trial(
            LLM.from_spec(model, base_url),
            max_steps=max_steps,
            save=save,
            say=typer.echo,
            only=only,
            repeat=repeat,
        )
    )


@app.command()
def demo(port: int = 0, open_window: Annotated[bool, typer.Option("--open/--no-open")] = True) -> None:
    """Open a live control plane with eight simulated agents. Needs no model, no key and no internet."""
    from .lab.demo import run as run_demo

    ensure_browser()
    try:
        asyncio.run(run_demo(port, open_window))
    except KeyboardInterrupt:
        out.print("Stopped.")


@app.command()
def doctor(model: Annotated[str | None, typer.Option(envvar="CUSTOMSHOUSE_MODEL")] = None) -> None:
    """Check that everything needed is in place, and fix what can be fixed."""
    from .plane.core import Plane, home

    ensure_browser()
    out.print("[green]ok[/]  Browser")
    Plane(data=home())
    out.print(f"[green]ok[/]  Records in {home()}")
    if not model:
        out.print("--  No model set. You only need one for `run`. The rest works without")
        return
    from .agent.llm import LLM, ModelError

    async def hello() -> None:
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        await LLM.from_spec(model).ask([{"role": "user", "content": 'Reply with {"ok": true}'}], schema)

    try:
        asyncio.run(hello())
        out.print(f"[green]ok[/]  {model} answers")
    except ModelError as e:
        out.print(f"[red]no[/]  {model}: {escape(str(e))}")
        raise typer.Exit(1) from e


@app.command()
def mcp() -> None:
    """Serve the guarded browser to an MCP client over stdio."""
    from .mcp_server import build

    build().run()


@app.command()
def providers() -> None:
    """List the model providers with a built-in address."""
    from .agent.llm import PROVIDERS

    typer.echo(json.dumps({name: {"url": url, "key": key} for name, (url, key) in PROVIDERS.items()}, indent=2))


if __name__ == "__main__":
    app()
