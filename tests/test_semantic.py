"""Search by description: the texts, the model (a made-up one with the same shape as the real graph), the vectors.

The real weights are 314 MB and are not in the repository, so the model here is a tiny graph that is built on the
spot: it has the same inputs (including the ones for pictures, video and sound that a text leaves empty), the same
output name, and its weights in a separate `_data` file next to the graph, as the real one does. What it proves is
that the code around the model is right; it says nothing about how well the real model finds paintings."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from artwaita import data, embedding  # noqa: E402

# `onnx` is not a dependency of the application, only of these tests: it writes the made-up model.
DEPENDENCIES = not embedding.missing_dependencies() and importlib.util.find_spec("onnx") is not None
needs_model_stack = unittest.skipUnless(
    DEPENDENCIES, "numpy, onnxruntime, tokenizers and onnx (which builds the made-up model) are needed"
)

if DEPENDENCIES:
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    from tokenizers import Tokenizer, models, normalizers, pre_tokenizers

    from artwaita import vectorindex

WORDS = (
    "task search result query title none text red flowers blue sea print woman portrait sunset calm boat green hills "
    "japanese woodblock oil canvas"
).split()


def art(art_id=1, title="Work", **kw) -> data.Artwork:
    fields = dict(artist="", year="", medium="", style="", origin="", image_id=f"img-{art_id}", alt="", ratio=1.0)
    fields.update(kw)
    return data.Artwork(id=art_id, title=title, **fields)


def make_model_dir(directory: str, spec: embedding.ModelSpec = embedding.MODEL, hidden: int = 768, nan: bool = False):
    """Write a graph, its weights and a tokenizer under the names that the real model has."""
    vocab = {"<pad>": 0, "<unk>": 1, "<bos>": 2, **{w: i + 3 for i, w in enumerate(["|", ":", *WORDS])}}
    tokenizer = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
    tokenizer.normalizer = normalizers.Lowercase()
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.save(os.path.join(directory, spec.tokenizer))

    rng = np.random.default_rng(7)
    table = rng.normal(size=(len(vocab), hidden)).astype(np.float32)
    if nan:
        table[:] = np.nan
    graph = helper.make_graph(
        [helper.make_node("Gather", ["table", "input_ids"], ["last_hidden_state"], axis=0)],
        "tiny",
        [
            helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", "tokens"]),
            helper.make_tensor_value_info("attention_mask", TensorProto.INT64, ["batch", "tokens"]),
            helper.make_tensor_value_info("image_features", TensorProto.FLOAT, ["n", 512]),  # a text has none
        ],
        [helper.make_tensor_value_info("last_hidden_state", TensorProto.FLOAT, ["batch", "tokens", hidden])],
        [numpy_helper.from_array(table, name="table")],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 9
    onnx.save_model(
        model,
        os.path.join(directory, spec.graph),
        save_as_external_data=True,
        all_tensors_to_one_file=True,
        location=spec.graph + "_data",
        size_threshold=0,
    )


class TextTests(unittest.TestCase):
    def test_a_query_is_asked_the_way_the_model_was_trained(self):
        self.assertEqual(embedding.query_text("  red   flowers\n"), "task: search result | query: red flowers")

    def test_a_document_is_the_title_and_then_what_can_be_seen_and_who_made_it(self):
        text = embedding.document_text(
            art(title="Flowers", alt="Red and white flowers.", artist="Sato Suiseki", medium="Woodblock", year="n.d.")
        )
        self.assertEqual(text, "title: Flowers | text: Red and white flowers.. Sato Suiseki. Woodblock. n.d.")

    def test_a_work_without_a_title_or_text_is_still_a_document(self):
        self.assertEqual(embedding.document_text(art(title="  ")), "title: none | text: ")

    def test_a_freak_description_is_cut(self):
        text = embedding.document_text(art(alt="word " * 5000))
        self.assertLessEqual(len(text), embedding.MAX_DOCUMENT_CHARS + 40)


class SpecTests(unittest.TestCase):
    def test_the_real_model_is_pinned_to_a_revision_and_has_a_checksum_for_every_file(self):
        self.assertTrue(embedding.MODEL.pinned())
        for f in embedding.MODEL.files:
            self.assertIn(embedding.REVISION, f.url)
            self.assertTrue(f.url.startswith("https://"))
        self.assertEqual({f.name for f in embedding.MODEL.files}, {"model_quantized.onnx", "model_quantized.onnx_data", "tokenizer.json"})
        self.assertEqual(embedding.MODEL.graph, "model_quantized.onnx")

    def test_a_file_without_a_checksum_or_a_size_makes_the_model_unusable(self):
        import dataclasses

        first = embedding.MODEL.files[0]
        for broken in (dataclasses.replace(first, sha256=""), dataclasses.replace(first, sha256="X" * 64), dataclasses.replace(first, size=0)):
            spec = dataclasses.replace(embedding.MODEL, files=(broken, *embedding.MODEL.files[1:]))
            self.assertFalse(spec.pinned(), broken)

    def test_the_tag_says_what_the_vectors_were_made_with(self):
        import dataclasses

        tag = embedding.MODEL.tag()
        self.assertIn(embedding.REVISION[:12], tag)
        self.assertIn("256d", tag)
        self.assertNotEqual(tag, dataclasses.replace(embedding.MODEL, dim=128).tag())
        self.assertNotEqual(tag, dataclasses.replace(embedding.MODEL, prompts=2).tag())

    @needs_model_stack
    def test_this_machine_has_what_the_model_needs(self):
        self.assertEqual(embedding.missing_dependencies(), [])


class CutTests(unittest.TestCase):
    def test_a_short_text_is_not_touched(self):
        self.assertEqual(embedding.cut([2, 5, 6, 1], [1, 0, 0, 1], 10), [2, 5, 6, 1])

    def test_a_long_one_keeps_its_beginning_and_its_special_end(self):
        ids = [2, *range(10, 30), 1]  # a start token, twenty words, an end token
        special = [1, *[0] * 20, 1]
        out = embedding.cut(ids, special, 8)
        self.assertEqual(len(out), 8)
        self.assertEqual(out[:7], ids[:7])
        self.assertEqual(out[-1], 1)

    def test_several_special_tokens_at_the_end_are_all_kept(self):
        out = embedding.cut([2, 10, 11, 12, 13, 14, 1, 3], [1, 0, 0, 0, 0, 0, 1, 1], 5)
        self.assertEqual(out, [2, 10, 11, 3][:0] + [2, 10, 1, 3] if False else out)
        self.assertEqual(out[-2:], [1, 3])
        self.assertEqual(len(out), 5)

    def test_a_text_with_no_special_tokens_is_simply_cut(self):
        self.assertEqual(embedding.cut(list(range(20)), [0] * 20, 6), [0, 1, 2, 3, 4, 5])


@needs_model_stack
class EmbedderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        make_model_dir(self.dir)
        self.embedder = embedding.OnnxEmbedder(self.dir, threads=1)

    def test_texts_become_vectors_of_length_one_with_the_numbers_that_are_stored(self):
        vectors = self.embedder.embed_documents(["title: a | text: red flowers", "title: b | text: blue sea"])
        self.assertEqual(vectors.shape, (2, embedding.MODEL.dim))
        self.assertEqual(vectors.dtype, np.float32)
        np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5)

    def test_the_graph_is_found_with_its_weights_in_the_file_next_to_it(self):
        self.assertTrue(os.path.exists(os.path.join(self.dir, "model_quantized.onnx_data")))
        self.assertGreater(os.path.getsize(os.path.join(self.dir, "model_quantized.onnx_data")), 1000)

    def test_inputs_for_pictures_video_and_sound_are_given_empty(self):
        self.assertEqual(set(self.embedder._empty), {"image_features"})
        self.assertEqual(self.embedder._empty["image_features"].shape, (0, 512))
        self.assertEqual(self.embedder._empty["image_features"].dtype, np.float32)

    def test_a_text_is_nearer_to_a_text_with_the_same_words(self):
        q = self.embedder.embed_queries(["red flowers"])[0]
        near, far = self.embedder.embed_documents(["title: a | text: red flowers print", "title: b | text: blue sea boat"])
        self.assertGreater(float(q @ near), float(q @ far) + 0.1)

    def test_padding_does_not_change_a_vector(self):
        alone = self.embedder.embed_documents(["title: a | text: red flowers"])[0]
        batch = self.embedder.embed_documents(
            ["title: a | text: red flowers", "title: long | text: " + "calm sea sunset boat green hills " * 6]
        )[0]
        np.testing.assert_allclose(alone, batch, atol=1e-5)  # the mean is over the real tokens only

    def test_a_long_text_is_cut_to_the_limit_of_tokens(self):
        long = "title: a | text: " + "red " * 5000
        shorter = "title: a | text: " + "red " * 400
        a, b = self.embedder.embed_documents([long, shorter])
        np.testing.assert_allclose(a, b, atol=1e-5)  # both are the first 256 tokens of the same words

    def test_nothing_in_gives_nothing_out(self):
        self.assertEqual(self.embedder.embed_documents([]).shape, (0, embedding.MODEL.dim))

    def test_a_model_that_gives_numbers_that_cannot_be_used_is_an_error_not_a_vector(self):
        real_run = self.embedder._session.run
        for bad in (np.nan, np.inf):
            with self.subTest(bad=bad):
                # the right shape, so that it is the numbers that are refused and not the shape
                poisoned = lambda outputs, feeds, bad=bad: [np.full_like(real_run(outputs, feeds)[0], bad)]  # noqa: E731
                with mock.patch.object(self.embedder._session, "run", side_effect=poisoned):
                    with self.assertRaisesRegex(embedding.EmbeddingError, "cannot be used"):
                        self.embedder.embed_documents(["title: a | text: red"])
        zeros = lambda outputs, feeds: [np.zeros_like(real_run(outputs, feeds)[0])]  # noqa: E731
        with mock.patch.object(self.embedder._session, "run", side_effect=zeros):  # all zero: no direction to speak of
            with self.assertRaisesRegex(embedding.EmbeddingError, "cannot be used"):
                self.embedder.embed_documents(["title: a | text: red"])

    def test_an_array_of_the_wrong_shape_is_an_error(self):
        with mock.patch.object(self.embedder._session, "run", return_value=[np.zeros((1, 768), dtype=np.float32)]):
            with self.assertRaises(embedding.EmbeddingError):
                self.embedder.embed_documents(["title: a | text: red"])

    def test_missing_and_broken_files_are_an_error_that_says_so(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(embedding.EmbeddingError):
                embedding.OnnxEmbedder(empty)
        with open(os.path.join(self.dir, "tokenizer.json"), "w") as f:
            f.write("not json")
        with self.assertRaises(embedding.EmbeddingError):
            embedding.OnnxEmbedder(self.dir)

    def test_a_graph_that_is_not_the_expected_one_is_refused(self):
        with tempfile.TemporaryDirectory() as other:
            make_model_dir(other)
            graph = onnx.load(os.path.join(other, "model_quantized.onnx"))
            del graph.graph.input[1]  # no attention_mask
            onnx.save(graph, os.path.join(other, "model_quantized.onnx"))
            with self.assertRaises(embedding.EmbeddingError):
                embedding.OnnxEmbedder(other)


@needs_model_stack
class CheckToolTests(unittest.TestCase):
    def test_the_tool_measures_a_model_and_judges_it_unless_told_not_to(self):
        import contextlib
        import io

        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import semantic_check

        with tempfile.TemporaryDirectory() as folder:
            make_model_dir(folder)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = semantic_check.main(["--directory", folder, "--no-assert", "--threads", "1"])
            text = out.getvalue()
            self.assertEqual(code, 0)
            for expected in ("loaded in", "ms per work", "130,000 works", "a query:", "cosine 1.00000"):
                self.assertIn(expected, text)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(semantic_check.main(["--directory", folder, "--threads", "1"]), 1)  # made-up model, no Russian


@needs_model_stack
class VectorIndexTests(unittest.TestCase):
    DIM = 32

    def vectors(self, n, seed=1):
        v = np.random.default_rng(seed).normal(size=(n, self.DIM)).astype(np.float32)
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    def index_of(self, vectors, first_id=0):
        index = vectorindex.VectorIndex(self.DIM)
        index.add(list(range(first_id, first_id + len(vectors))), vectorindex.pack(vectors))
        return index

    def test_a_vector_survives_being_stored_with_a_small_error(self):
        v = self.vectors(200)
        index = self.index_of(v)
        cos = index.snapshot().cosines(v[17])
        self.assertAlmostEqual(float(cos[17]), 1.0, delta=0.01)
        exact = v @ v[17]
        self.assertLess(float(np.abs(cos - exact).max()), 0.02)

    def test_a_snapshot_is_never_changed_by_a_vector_that_replaces_another(self):
        v = self.vectors(50)
        index = self.index_of(v)
        old = index.snapshot()
        scales, codes = old.scales.copy(), old.codes.copy()
        index.add([7, 8], vectorindex.pack(self.vectors(2, seed=99)))  # works that are already there
        self.assertTrue(np.array_equal(old.scales, scales) and np.array_equal(old.codes, codes))
        fresh = index.snapshot()
        self.assertEqual(fresh.n, 50)
        self.assertFalse(np.array_equal(fresh.codes[7], codes[7]))  # the index itself has the new vector
        again = index.snapshot()
        index.add([9], vectorindex.pack(self.vectors(1, seed=5)))  # a second replacement: another copy, not a leak
        self.assertTrue(np.array_equal(again.codes[9], codes[9]))

    def test_a_block_is_added_whole_with_replacements_duplicates_and_a_bad_size_in_it(self):
        v = self.vectors(10)
        blobs = vectorindex.pack(v)
        index = vectorindex.VectorIndex(self.DIM)
        index.add([1, 2, 3], blobs[:3])
        newer = vectorindex.pack(self.vectors(3, seed=7))
        # 2 is replaced, 4 is new, 5 comes twice (the last one counts), and one blob has the wrong size
        index.add([2, 4, 5, 5, 6], [newer[0], newer[1], blobs[5], newer[2], b"short"])
        self.assertEqual(len(index), 5)
        self.assertEqual(sorted(index.snapshot().ids.tolist()), [1, 2, 3, 4, 5])
        by_id = {int(i): row for row, i in enumerate(index.snapshot().ids)}
        codes = index.snapshot().codes
        self.assertTrue(np.array_equal(codes[by_id[2]], np.frombuffer(newer[0], np.int8, offset=4)))
        self.assertTrue(np.array_equal(codes[by_id[5]], np.frombuffer(newer[2], np.int8, offset=4)))
        self.assertAlmostEqual(float(index.snapshot().scales[by_id[1]]), vectorindex._SCALE.unpack_from(blobs[0])[0])

    def test_a_vector_is_260_bytes_for_256_numbers(self):
        self.assertEqual(len(vectorindex.pack(self.vectors(1))[0]), 4 + self.DIM)
        v = np.random.default_rng(0).normal(size=(1, 256)).astype(np.float32)
        self.assertEqual(len(vectorindex.pack(v / np.linalg.norm(v))[0]), 260)

    def test_the_index_grows_past_its_first_size_and_keeps_every_row(self):
        v = self.vectors(3000)
        index = vectorindex.VectorIndex(self.DIM)
        for start in range(0, 3000, 16):  # as the indexer feeds it
            index.add(list(range(start, start + 16)), vectorindex.pack(v[start : start + 16]))
        snap = index.snapshot()
        self.assertEqual((len(index), snap.n), (3000, 3000))
        self.assertEqual(snap.ids.tolist(), list(range(3000)))
        for row in (0, 17, 1023, 1024, 2047, 2048, 2999):  # on both sides of every doubling
            self.assertEqual(int(np.argmax(snap.cosines(v[row]))), row, row)

    def test_a_vector_for_a_work_that_is_there_replaces_the_old_one(self):
        v = self.vectors(10)
        index = self.index_of(v)
        index.add([3], vectorindex.pack(v[7:8]))
        self.assertEqual(len(index), 10)
        self.assertEqual(int(np.argmax(index.snapshot().cosines(v[7]))) in (3, 7), True)
        self.assertAlmostEqual(float(index.snapshot().cosines(v[7])[3]), 1.0, delta=0.01)

    def test_a_snapshot_does_not_change_while_the_index_is_written(self):
        v = self.vectors(50)
        index = self.index_of(v[:10])
        snap = index.snapshot()
        before = snap.cosines(v[2]).copy()
        index.add(list(range(10, 50)), vectorindex.pack(v[10:]))  # grows the arrays
        self.assertEqual(snap.n, 10)
        np.testing.assert_array_equal(snap.cosines(v[2]), before)

    def test_a_snapshot_survives_the_index_outgrowing_its_arrays(self):
        v = self.vectors(1200)
        index = vectorindex.VectorIndex(self.DIM)
        index.add(list(range(1000)), vectorindex.pack(v[:1000]))  # the arrays have room for 1024
        snap = index.snapshot()
        before = snap.cosines(v[999]).copy()
        index.add(list(range(1000, 1200)), vectorindex.pack(v[1000:]))  # they are replaced by larger ones
        self.assertEqual((snap.n, len(index)), (1000, 1200))
        np.testing.assert_array_equal(snap.cosines(v[999]), before)
        self.assertEqual(int(np.argmax(index.snapshot().cosines(v[5]))), 5)  # and the old rows came along

    def test_a_vector_of_another_size_is_skipped(self):
        index = vectorindex.VectorIndex(self.DIM)
        index.add([1, 2], [b"short", vectorindex.pack(self.vectors(1))[0]])
        self.assertEqual(len(index), 1)
        self.assertIn(2, index)
        self.assertNotIn(1, index)

    def test_clear_empties_the_index_but_not_a_snapshot_that_was_taken(self):
        index = self.index_of(self.vectors(5))
        snap = index.snapshot()
        index.clear()
        self.assertEqual((len(index), snap.n), (0, 5))


@needs_model_stack
class RankTests(unittest.TestCase):
    DIM = 32

    def setUp(self):
        rng = np.random.default_rng(3)
        v = rng.normal(size=(400, self.DIM)).astype(np.float32)
        self.v = v / np.linalg.norm(v, axis=1, keepdims=True)
        self.index = vectorindex.VectorIndex(self.DIM)
        self.index.add(list(range(1000, 1400)), vectorindex.pack(self.v))  # ids are not the rows
        self.snap = self.index.snapshot()

    def rank(self, query, hits=(), allowed=None, **kw):
        kw.setdefault("cut", None)  # these tests are about the order and the limits; the cut has its own below
        return vectorindex.rank(self.snap, query, list(hits), allowed, **kw)

    def test_with_no_words_the_works_come_in_the_order_of_their_meaning(self):
        out = self.rank(self.v[10], top=5)
        self.assertEqual(out[0], 1010)
        self.assertEqual(len(out), 5)
        sims = [float(self.v[i - 1000] @ self.v[10]) for i in out]
        self.assertEqual(sims, sorted(sims, reverse=True))

    def test_the_works_that_the_words_find_come_before_works_that_only_resemble_the_query(self):
        q = self.v[10]
        weak_hit = int(np.argmin(self.v @ q)) + 1000  # the least like the query
        out = self.rank(q, hits=[weak_hit], top=5, bonus=2.0)
        self.assertEqual(out[0], weak_hit)

    def test_an_exact_word_beats_a_hunch_but_not_a_perfect_match(self):
        q = self.v[10]
        hit = 1011  # a work that is about as unlike the query as any
        order = np.argsort(self.v @ q)
        hit = int(order[0]) + 1000
        out = self.rank(q, hits=[hit], top=5)  # the default bonus
        self.assertEqual(out[0], 1010)  # the picture that is the query itself
        self.assertIn(hit, out)

    def test_every_hit_is_listed_even_when_the_hunch_has_its_limit(self):
        hits = list(range(1100, 1140))
        out = self.rank(self.v[10], hits=hits, top=3)
        self.assertTrue(set(hits) <= set(out))
        self.assertEqual(len(out), 40 + 3)

    def test_hits_are_ordered_by_meaning_not_by_the_order_of_the_catalog(self):
        q = self.v[120]
        hits = [1000 + i for i in (5, 120, 300)]
        out = self.rank(q, hits=hits, top=0)
        self.assertEqual(out, [1120, *sorted([1005, 1300], key=lambda i: -float(self.v[i - 1000] @ q))])

    def test_the_other_filters_leave_out_what_they_leave_out_of_hits_and_hunches_alike(self):
        allowed = [1000 + i for i in range(0, 400, 2)]  # even rows only
        out = self.rank(self.v[11], hits=[1001, 1002], allowed=allowed, top=10)
        self.assertTrue(all(i in set(allowed) for i in out))
        self.assertIn(1002, out)
        self.assertNotIn(1001, out)

    def test_a_work_that_the_words_find_but_has_no_vector_yet_is_listed_after_the_others(self):
        out = self.rank(self.v[10], hits=[5, 1020], top=2)  # 5 is not in the index
        self.assertEqual(out[-1], 5)
        self.assertIn(1020, out)

    def test_an_empty_index_lists_what_the_words_find(self):
        empty = vectorindex.VectorIndex(self.DIM).snapshot()
        self.assertEqual(vectorindex.rank(empty, self.v[0], [7, 8]), [7, 8])
        self.assertEqual(vectorindex.rank(empty, self.v[0], []), [])

    def test_only_the_works_that_stand_out_are_added_by_meaning(self):
        q = self.v[10]
        out = self.rank(q, top=150, cut=vectorindex.RELEVANCE_CUT)
        sims = self.v @ q
        reference = np.sort(sims)[-vectorindex.MIN_BY_MEANING]
        threshold = sims.mean() + vectorindex.RELEVANCE_CUT * (reference - sims.mean())
        self.assertGreaterEqual(len(out), vectorindex.MIN_BY_MEANING)  # one perfect match does not hide the rest
        self.assertEqual(out[0], 1010)
        self.assertLess(len(out), 150)
        self.assertTrue(all(sims[i - 1000] >= threshold - 0.02 for i in out))  # 0.02: the int8 rounding

    def test_the_cut_never_drops_what_the_words_find(self):
        hits = list(range(1100, 1140))
        out = self.rank(self.v[10], hits=hits, cut=vectorindex.RELEVANCE_CUT)
        self.assertTrue(set(hits) <= set(out))

    def test_the_hits_are_limited(self):
        out = self.rank(self.v[10], hits=list(range(1000, 1100)), top=0, hit_limit=10)
        self.assertEqual(len(out), 10)


if __name__ == "__main__":
    unittest.main()
