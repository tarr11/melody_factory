"""Tests for safe server-side Markdown rendering and `/specs` + `/item/<id>` spec placement."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from factory.config import FactoryConfig, PoolConfig
from factory.markdown_render import render_markdown
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.web import build_status_payload, render_specs_tab
from factory.web_detail import build_item_detail_payload, render_item_detail_page


class MarkdownRenderTests(unittest.TestCase):
    def test_renders_spec_meta_headings_tables_fenced_code_lists_and_blocks_xss(self) -> None:
        raw = "\n".join(
            [
                "item: stage1b-probe-rust",
                "melody_class: single_module_rust",
                "allowed_languages: rust",
                "",
                "## Outcome",
                "- Remove `alert_email` and `Plan.*` in `open/control/melody-probe/src/lib.rs`.",
                "- Escape <script>alert('xss')</script> and block [bad](javascript:alert(1)) while keeping [docs](docs/overview.md).",
                "",
                "| Metric | Cost |",
                "| :--- | ---: |",
                "| `begin_tx` | **0 RTT** \| local |",
                "",
                "```score",
                "release Prod for App {",
                "  use { Sqlite }",
                "}",
                "```",
            ]
        )
        html_out = render_markdown(raw)
        self.assertIn("md-meta-pill", html_out)
        self.assertIn("stage1b-probe-rust", html_out)
        self.assertIn("<h2>Outcome</h2>", html_out)
        self.assertIn('<code class="md-inline-code">Plan.*</code>', html_out)
        self.assertIn("open/control/melody-probe/src/lib.rs", html_out)
        self.assertIn("&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;", html_out)
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("href=\"javascript:", html_out)
        self.assertIn('href="docs/overview.md"', html_out)
        self.assertIn("<table>", html_out)
        self.assertIn("<strong>0 RTT</strong> | local", html_out)
        self.assertIn('<div class="md-code-lang">score</div>', html_out)
        self.assertIn("release Prod for App {", html_out)

    def test_item_detail_places_open_rendered_spec_above_attempt_history_and_specs_tab_renders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "f.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("s1b", "Drop Probe email", human_summary="Clean Probe Rust provider")
                spec = validate_acceptance_spec(
                    "\n".join(
                        [
                            "item: s1b",
                            "allowed_languages: rust",
                            "## Outcome",
                            "Remove `alert_email` from `melody-probe`.",
                            "Keep `Sqlite` target clean.",
                            "## Non-goals",
                            "- No `.score` edits.",
                            "- No external deps.",
                            "## Sketch",
                            "```rust",
                            "pub fn clean() -> bool {",
                            "    true",
                            "}",
                            "```",
                            "# Verified via cargo test -p melody-probe",
                        ]
                    ),
                    approved_by="Doug",
                )
                store.attach_spec(spec)
                det = build_item_detail_payload(cfg, store, "s1b")
                assert det is not None
                item_html = render_item_detail_page(det, csrf_token="tok")
                self.assertLess(item_html.index("Sealed Acceptance Spec"), item_html.index("Attempt History"))
                self.assertIn('<div class="md-code-lang">rust</div>', item_html)
                self.assertNotIn("<form", item_html)

                status_payload = build_status_payload(cfg, store)
                specs_html = render_specs_tab(status_payload)
                self.assertIn("Sealed Acceptance Specs &amp; Agreed Contracts", specs_html)
                self.assertIn("<h2>Outcome</h2>", specs_html)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
