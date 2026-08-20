"""Textual TUI for Azure AI Foundry model pricing.

Flow:  pick a Region  ->  pick a Model  ->  see per-SKU Input / Cached Input /
Output prices  ->  select a deployment for its quota and a direct Azure Retail
Prices API link.  Launched via ``foundry_pricing.py tui``.
"""
from __future__ import annotations

import argparse
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

import foundry_pricing as fp


class FilterScreen(Screen):
    """Base screen: a filter box above a selectable list, populated by a worker."""

    BINDINGS = [
        Binding("escape", "go_back", "Back"),
        Binding("q", "quit_app", "Quit"),
    ]

    filter_placeholder = "Type to filter..."
    loading_text = "Loading..."

    def __init__(self) -> None:
        super().__init__()
        self._all: list[tuple[str, str]] = []  # (label, value)

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical():
            yield Label(self.loading_text, id="status")
            yield Input(placeholder=self.filter_placeholder, id="filter")
            yield OptionList(id="items")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#items", OptionList).can_focus = True
        self.run_worker(self._load_worker, thread=True, exclusive=True)

    # -- data loading (runs in a thread) ------------------------------------
    def load(self) -> list[tuple[str, str]]:  # pragma: no cover - overridden
        raise NotImplementedError

    def _load_worker(self) -> None:
        try:
            items = self.load()
            self.app.call_from_thread(self._populate, items)
        except Exception as exc:  # surface errors instead of a silent hang
            self.app.call_from_thread(self._show_error, str(exc))

    def _populate(self, items: list[tuple[str, str]]) -> None:
        self._all = items
        self.query_one("#status", Label).update(
            f"{len(items)} results — filter and press Enter"
        )
        self._render_items(items)
        self.query_one("#filter", Input).focus()

    def _show_error(self, message: str) -> None:
        self.query_one("#status", Label).update(f"[red]Error:[/] {message}")

    def _render_items(self, items: list[tuple[str, str]]) -> None:
        ol = self.query_one("#items", OptionList)
        ol.clear_options()
        for label, value in items:
            ol.add_option(Option(label, id=value))

    # -- filtering ----------------------------------------------------------
    def on_input_changed(self, event: Input.Changed) -> None:
        term = event.value.strip().lower()
        items = [it for it in self._all if term in it[0].lower()] if term else self._all
        self._render_items(items)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        ol = self.query_one("#items", OptionList)
        if ol.option_count:
            self.choose(ol.get_option_at_index(0).id)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.choose(event.option.id)

    def on_key(self, event) -> None:
        # Down-arrow from the filter box moves focus into the list.
        if event.key == "down" and self.query_one("#filter", Input).has_focus:
            ol = self.query_one("#items", OptionList)
            if ol.option_count:
                ol.focus()
                ol.highlighted = 0
                event.stop()

    # -- actions ------------------------------------------------------------
    def choose(self, value: str | None) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def action_go_back(self) -> None:
        if len(self.app.screen_stack) > 1:
            self.app.pop_screen()

    def action_quit_app(self) -> None:
        self.app.exit()


class RegionScreen(FilterScreen):
    filter_placeholder = "Filter regions..."
    loading_text = "Loading regions..."

    def load(self) -> list[tuple[str, str]]:
        app: FoundryApp = self.app  # type: ignore[assignment]
        token = app.get_token()
        locations = fp.fetch_model_locations(app.cfg.subscription, token)
        return [(f"{disp}  ({arm})", arm) for arm, disp in locations]

    def choose(self, value: str | None) -> None:
        if value:
            self.app.push_screen(ModelScreen(value))


class ModelScreen(FilterScreen):
    filter_placeholder = "Filter models..."

    def __init__(self, region: str) -> None:
        super().__init__()
        self._region = region
        self.loading_text = f"Loading models in {region}..."

    def load(self) -> list[tuple[str, str]]:
        app: FoundryApp = self.app  # type: ignore[assignment]
        token = app.get_token()
        models = fp.fetch_models(app.cfg.subscription, self._region, token)
        names = sorted({m.get("name") for m in models if m.get("name")})
        return [(name, name) for name in names]

    def choose(self, value: str | None) -> None:
        if value:
            self.app.push_screen(PriceScreen(self._region, value))


class PriceScreen(Screen):
    BINDINGS = [
        Binding("escape", "go_back", "Back"),
        Binding("q", "quit_app", "Quit"),
    ]

    def __init__(self, region: str, model: str) -> None:
        super().__init__()
        self._region = region
        self.model = model
        self._quota: dict[str, Any] = {}
        self._links: dict[str, str] = {}
        self._prices: dict[str, list[tuple[str, float]]] = {}
        self._tier: dict[str, Any] | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Label(f"[b]{self.model}[/]  ({self._region})", id="title")
            yield Label("Resolving pricing...", id="status")
            yield DataTable(id="prices")
        yield Footer()

    def on_mount(self) -> None:
        self.run_worker(self._load_worker, thread=True, exclusive=True)

    def _load_worker(self) -> None:
        try:
            app: FoundryApp = self.app  # type: ignore[assignment]
            token = app.get_token()
            rows = fp.resolve_model_pricing(
                app.cfg.subscription, self._region, self.model,
                token=token,
                with_quota=not getattr(app.cfg, "no_quota", False),
            )
            summary = fp.build_price_summary(rows, self._region, app.cfg.priority)
            quota = {r.get("sku"): r["quota"] for r in rows if r.get("quota")}
            links = fp.build_price_links(rows, self._region)
            sources = sorted({r.get("price_source") for r in rows if r.get("price_source")})
            tier = None
            if not getattr(app.cfg, "no_quota", False):
                tier = fp.fetch_quota_tier(app.cfg.subscription, token)
            self.app.call_from_thread(self._show, summary, sources, quota, links, tier)
        except Exception as exc:
            self.app.call_from_thread(self._error, str(exc))

    def _show(self, summary: list[tuple[str, list[tuple[str, float]]]],
              sources: list[str], quota: dict[str, Any], links: dict[str, str],
              tier: dict[str, Any] | None = None) -> None:
        status = self.query_one("#status", Label)
        table = self.query_one("#prices", DataTable)
        if not summary:
            status.update("No token pricing found for this model in this region.")
            return
        self._quota = quota
        self._links = links
        self._tier = tier
        self._prices = {sku: prices for sku, prices in summary}
        src = f"  [dim](source: {', '.join(sources)})[/]" if sources else ""
        status.update(f"Prices are USD per 1M tokens.{src}  "
                      "Select a deployment (Enter) for quota + the pricing API link.")
        labels: list[str] = []
        for _sku, prices in summary:
            for label, _price in prices:
                if label not in labels:
                    labels.append(label)
        table.cursor_type = "row"
        table.add_column("Deployment (SKU)")
        for label in labels:
            table.add_column(label)
        for sku, prices in summary:
            price_map = dict(prices)
            cells = [sku] + [
                fp.fmt_price(price_map[label]) if label in price_map else "—"
                for label in labels
            ]
            table.add_row(*cells, key=sku)
        table.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        sku = event.row_key.value
        if sku is None:
            return
        self.app.push_screen(DeploymentDetailScreen(
            self.model, self._region, sku,
            self._prices.get(sku, []),
            self._quota.get(sku),
            self._links.get(sku),
            self._tier,
        ))

    def _error(self, message: str) -> None:
        self.query_one("#status", Label).update(f"[red]Error:[/] {message}")

    def action_go_back(self) -> None:
        self.app.pop_screen()

    def action_quit_app(self) -> None:
        self.app.exit()


class DeploymentDetailScreen(Screen):
    """Drill-down for a single deployment SKU: prices, quota, pricing API link."""

    BINDINGS = [
        Binding("escape", "go_back", "Back"),
        Binding("q", "quit_app", "Quit"),
    ]

    def __init__(self, model: str, region: str, sku: str,
                 prices: list[tuple[str, float]], quota: dict[str, Any] | None,
                 link: str | None, tier: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.model = model
        self._region = region
        self.sku = sku
        self._prices = prices
        self._quota = quota
        self._link = link
        self._tier = tier

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Label(f"[b]{self.model}[/]  •  [b]{self.sku}[/]  ({self._region})", id="title")

            yield Label("[b]Prices[/] [dim](USD per 1M tokens)[/]", classes="section")
            if self._prices:
                lines = "\n".join(f"  {label}: {fp.fmt_price(price)}"
                                  for label, price in self._prices)
            else:
                lines = "  [dim]No token prices found.[/]"
            yield Static(lines, id="detail-prices")

            yield Label("[b]Quota[/]", classes="section")
            if self._quota:
                yield Static(f"  {fp._fmt_quota(self._quota)}", id="detail-quota")
            else:
                yield Static("  [dim]No quota found for this deployment in this "
                             "subscription/region.[/]", id="detail-quota")

            yield Label("[b]Pricing API[/] [dim](Azure Retail Prices)[/]", classes="section")
            if self._link:
                yield Static(self._link, id="detail-link", markup=False)
            else:
                yield Static("  No direct pricing link (no retail match).", id="detail-link")

            yield Label("[b]Quota Tier[/] [dim](Azure OpenAI quotas & limits)[/]",
                        classes="section")
            if self._tier:
                yield Static(f"  [b]{fp._fmt_quota_tier(self._tier)}[/]",
                             id="detail-tier-value")
            else:
                yield Static("  [dim]Subscription quota tier unavailable "
                             "(preview API or insufficient permissions).[/]",
                             id="detail-tier-value")
            yield Static(fp.QUOTA_TIER_URL, id="detail-tier", markup=False)
        yield Footer()

    def action_go_back(self) -> None:
        self.app.pop_screen()

    def action_quit_app(self) -> None:
        self.app.exit()



class FoundryApp(App):
    CSS = """
    #status { color: $text-muted; padding: 0 1; }
    #title { padding: 1 1 0 1; }
    .section { padding: 1 1 0 1; }
    #detail-prices, #detail-quota { padding: 0 1; }
    #detail-link { padding: 0 1; color: $text-muted; }
    #detail-tier-value { padding: 0 1; }
    #detail-tier { padding: 0 1 1 1; color: $text-muted; }
    OptionList { height: 1fr; }
    DataTable { height: 1fr; }
    """
    TITLE = "Azure AI Foundry Pricing"

    def __init__(self, cfg: argparse.Namespace) -> None:
        super().__init__()
        self.cfg = cfg
        self._token: str | None = None

    def on_mount(self) -> None:
        self.push_screen(RegionScreen())

    def get_token(self) -> str:
        if self._token is None:
            self._token = fp.get_arm_token()
        return self._token


def run_tui(args: argparse.Namespace) -> None:
    if not getattr(args, "priority", False):
        args.priority = False
    FoundryApp(args).run()
