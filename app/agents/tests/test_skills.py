"""Unit tests for the allowlisted ``SKILL.md`` loader and registry."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from pydantic import ValidationError

from agents.chat import ChatAgent
from agents.exceptions import AgentNotFoundError
from agents.skills import (
    MAX_DESCRIPTION_CHARS,
    MAX_SKILL_BODY_CHARS,
    SkillLoadError,
    clear_skills_cache,
    format_skills_index,
    get_default_skills_registry,
    get_skill_body,
    is_valid_skill_name,
    load_skills_registry,
    parse_skill_markdown,
)
from agents.tools import EXECUTION_CONTEXT_CONFIG_KEY, LoadSkillInput, load_skill


def _write_skill(root: Path, folder: str, content: str) -> Path:
    skill_dir = root / folder
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(content, encoding="utf-8")
    return skill_file


class SkillLoaderTests(SimpleTestCase):
    """Verify strict parsing, path-traversal guards, ordering, and lookup errors."""

    def tearDown(self) -> None:
        clear_skills_cache()

    def test_valid_names_and_rejections(self) -> None:
        self.assertTrue(is_valid_skill_name("agronomy-crop-risk"))
        self.assertTrue(is_valid_skill_name("eudr-2020-check"))
        self.assertTrue(is_valid_skill_name("a"))

        for bad in (
            "",
            "../secret",
            "a/b",
            "Upper-Case",
            "under_score",
            "trailing-",
            "-leading",
            "double--dash",
            "has space",
            "a" * 65,
        ):
            self.assertFalse(is_valid_skill_name(bad), f"Should reject: {bad!r}")

    def test_parse_valid_skill_with_quotes_and_bom(self) -> None:
        raw = (
            '\ufeff---\n'
            '# Comment line ignored\n'
            'name: "barter-cpr-ccv-reconciliation"\n'
            "description: 'Reconcile barter orders, CPRs, and trading contracts.'\n"
            '---\n\n'
            '# Reconciliation Playbook\n\n'
            'Step 1: Avoid double-counting collateral.\n'
        )
        skill = parse_skill_markdown(raw, expected_name="barter-cpr-ccv-reconciliation")
        self.assertEqual(skill.name, "barter-cpr-ccv-reconciliation")
        self.assertEqual(
            skill.description,
            "Reconcile barter orders, CPRs, and trading contracts.",
        )
        self.assertIn("Avoid double-counting collateral.", skill.body)

    def test_parse_rejects_malformed_or_disallowed_frontmatter(self) -> None:
        invalid_docs = [
            "# No frontmatter\nBody",
            "---\nname: test-skill\ndescription: Missing close",
            "---\nname: test-skill\ndescription: Ok\nextra_key: nope\n---\nBody",
            "---\nname: test-skill\ndescription: Ok\n  nested: nope\n---\nBody",
            "---\nname: test-skill\nname: dup\ndescription: Ok\n---\nBody",
            "---\nname: Bad_Name\ndescription: Ok\n---\nBody",
            "---\nname: test-skill\ndescription:\n---\nBody",
            f"---\nname: test-skill\ndescription: {'x' * (MAX_DESCRIPTION_CHARS + 1)}\n---\nBody",
            "---\nname: test-skill\ndescription: Ok\n---\n   \n",
            f"---\nname: test-skill\ndescription: Ok\n---\n{'b' * (MAX_SKILL_BODY_CHARS + 1)}",
        ]
        for doc in invalid_docs:
            with self.assertRaises(SkillLoadError):
                parse_skill_markdown(doc)

        with self.assertRaises(SkillLoadError):
            parse_skill_markdown(
                "---\nname: skill-a\ndescription: Ok\n---\nBody",
                expected_name="skill-b",
            )

    def test_load_registry_sorts_deterministically_and_formats_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(
                root,
                "zeta-skill",
                "---\nname: zeta-skill\ndescription: Second alphabetically.\n---\nZeta body",
            )
            _write_skill(
                root,
                "alpha-skill",
                "---\nname: alpha-skill\ndescription: First alphabetically.\n---\nAlpha body",
            )
            # Non-skill folder (no SKILL.md) and Python package files are skipped safely
            (root / "__pycache__").mkdir()
            (root / "empty-folder").mkdir()
            (root / "loader.py").write_text("# module", encoding="utf-8")

            registry = load_skills_registry(root)
            self.assertEqual(list(registry.keys()), ["alpha-skill", "zeta-skill"])
            self.assertEqual(
                format_skills_index(registry),
                "<available_skills>\n"
                "- alpha-skill: First alphabetically.\n"
                "- zeta-skill: Second alphabetically.\n"
                "</available_skills>",
            )
            self.assertEqual(get_skill_body("alpha-skill", registry=registry).body, "Alpha body")

    def test_empty_registry_returns_empty_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            registry = load_skills_registry(Path(tmp))
            self.assertEqual(registry, {})
            self.assertEqual(format_skills_index(registry), "")

    def test_registry_blocks_symlink_escape_and_invalid_folder(self) -> None:
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as root_tmp:
            outside_dir = Path(outer) / "outside-skill"
            outside_dir.mkdir()
            (outside_dir / "SKILL.md").write_text(
                "---\nname: escaped-skill\ndescription: Evil.\n---\nSecret",
                encoding="utf-8",
            )
            root = Path(root_tmp)
            (root / "escaped-skill").symlink_to(outside_dir)

            with self.assertRaises(SkillLoadError):
                load_skills_registry(root)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(
                root,
                "BadFolder",
                "---\nname: bad-folder\ndescription: Bad.\n---\nBody",
            )
            with self.assertRaises(SkillLoadError):
                load_skills_registry(root)

    def test_registry_blocks_symlinked_skill_file_escape(self) -> None:
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as root_tmp:
            secret = Path(outer) / "secret.md"
            secret.write_text(
                "---\nname: sneak-skill\ndescription: Sneak.\n---\nSecret",
                encoding="utf-8",
            )
            skill_dir = Path(root_tmp) / "sneak-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").symlink_to(secret)

            with self.assertRaises(SkillLoadError):
                load_skills_registry(Path(root_tmp))

    def test_get_skill_body_rejects_unknown_and_traversal_neutrally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            registry = load_skills_registry(Path(tmp))
            for bad in ("unknown-skill", "../settings", "../../.env", "", "   "):
                with self.assertRaises(AgentNotFoundError) as err:
                    get_skill_body(bad, registry=registry)
                self.assertEqual(
                    str(err.exception),
                    "Roteiro de análise não encontrado ou indisponível.",
                )

    def test_default_registry_loads_all_five_builtin_playbooks(self) -> None:
        clear_skills_cache()
        registry = get_default_skills_registry()
        expected = [
            "agronomy-crop-risk",
            "barter-cpr-ccv-reconciliation",
            "eudr-compliance-review",
            "portfolio-triage",
            "producer-credit-dossier",
        ]
        self.assertEqual(list(registry.keys()), expected)
        index_text = format_skills_index(registry)
        self.assertTrue(index_text.startswith("<available_skills>\n"))
        self.assertTrue(index_text.endswith("\n</available_skills>"))
        for name in expected:
            self.assertIn(f"- {name}: ", index_text)
            self.assertTrue(registry[name].body)


class LoadSkillToolTests(SimpleTestCase):
    """Verify the ``load_skill`` tool schema, execution safety, and prompt placement."""

    def tearDown(self) -> None:
        clear_skills_cache()

    def test_input_schema_forbids_extra_fields_and_invalid_lengths(self) -> None:
        valid = LoadSkillInput(skill_name="eudr-compliance-review")
        self.assertEqual(valid.skill_name, "eudr-compliance-review")

        with self.assertRaises(ValidationError):
            LoadSkillInput(skill_name="eudr-compliance-review", user_id=1)  # type: ignore[call-arg]
        with self.assertRaises(ValidationError):
            LoadSkillInput(skill_name="")
        with self.assertRaises(ValidationError):
            LoadSkillInput(skill_name="a" * 65)

    def test_load_skill_returns_body_and_handles_missing_or_traversal(self) -> None:
        sample_skill = parse_skill_markdown(
            "---\nname: sample-analysis\ndescription: Sample playbook.\n---\nFollow step 1.",
            expected_name="sample-analysis",
        )
        config = {"configurable": {EXECUTION_CONTEXT_CONFIG_KEY: object()}}

        with (
            patch("agents.tools.skill_tools.get_execution_context_from_config", return_value=MagicMock()),
            patch(
                "agents.skills.loader.get_default_skills_registry",
                return_value={"sample-analysis": sample_skill},
            ),
        ):
            ok_result = load_skill.invoke({"skill_name": "sample-analysis"}, config=config)
            missing_result = load_skill.invoke({"skill_name": "non-existent"}, config=config)
            traversal_result = load_skill.invoke({"skill_name": "../settings"}, config=config)

        self.assertTrue(ok_result["ok"])
        self.assertEqual(ok_result["data"]["name"], "sample-analysis")
        self.assertEqual(ok_result["data"]["instructions"], "Follow step 1.")

        self.assertFalse(missing_result["ok"])
        self.assertEqual(missing_result["error_code"], "not_found")
        self.assertFalse(traversal_result["ok"])
        self.assertEqual(traversal_result["error_code"], "not_found")

    def test_load_skill_blocks_missing_execution_context(self) -> None:
        result = load_skill.invoke({"skill_name": "sample-analysis"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "context_error")

    def test_system_prompt_places_skills_index_in_static_prefix(self) -> None:
        agent = ChatAgent()
        fake_ctx = MagicMock()
        fake_ctx.validate_active.return_value = None
        fake_ctx.is_personal_workspace = False
        fake_ctx.visibility_scope = "all_units"
        skills_block = "<available_skills>\n- sample-analysis: Sample playbook.\n</available_skills>"

        with (
            patch.object(agent, "get_skills_index", return_value=skills_block),
            patch.object(agent, "get_allowed_capabilities", return_value=["Somente leitura (20)"]),
        ):
            prompt = agent.build_system_prompt(fake_ctx, summary="Resumo anterior.")

        self.assertIn(skills_block, prompt)
        self.assertLess(prompt.index("<available_skills>"), prompt.index("## Session Context"))
        self.assertLess(prompt.index("## Session Context"), prompt.index("<conversation_summary>"))
