"""Exercise the shared backend on a Huf installation without LlamaIndex."""

import importlib.util
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import frappe


class TestOptionalLlamaIndex(TestCase):
	def test_backend_imports_without_llama_index(self):
		path = Path(__file__).resolve().parents[1] / "backends" / "llamaindex_base.py"
		spec = importlib.util.spec_from_file_location(
			"huf.ai.knowledge.backends._without_llama_index", path
		)
		module = importlib.util.module_from_spec(spec)
		with patch.dict(sys.modules, {"llama_index.core": None}):
			spec.loader.exec_module(module)

		self.assertFalse(module.LLAMAINDEX_AVAILABLE)

		class Backend(module.LlamaIndexBackend):
			_backend_type = "test"

			def _validate_config(self):
				raise AssertionError("Dependency validation should run before configuration.")

			def _create_vector_store(self):
				raise AssertionError("An unavailable vector store must never be created.")

			def delete_chunks(self, input_id):
				raise NotImplementedError

			def clear(self):
				raise NotImplementedError

			def get_stats(self):
				raise NotImplementedError

		with self.assertRaisesRegex(frappe.ValidationError, "llama-index-core is required"):
			Backend().initialize("test-source", {})
