from types import SimpleNamespace

import pytest

from backend.rag.embedder import _BGEM3Wrapper, _hash_embedding


@pytest.mark.parametrize("invalid_row", [None, [], [1.0], [True] * 1024, [float("nan")] * 1024])
def test_invalid_dense_row_falls_back_as_one_consistent_hash_batch(invalid_row):
    texts = ["first research document", "second research document"]
    wrapper = _BGEM3Wrapper()
    wrapper._model = SimpleNamespace(encode=lambda *_args, **_kwargs: {
        "dense_vecs": [[0.5] * 1024, invalid_row], "lexical_weights": [{"1": 1.0}, {}],
    })
    result = wrapper.encode(texts)
    assert result.model_name == "hash"
    assert result.dim == 1024
    assert result.dense == [_hash_embedding(text, 1024) for text in texts]


def test_missing_dense_output_declares_hash_backend():
    wrapper = _BGEM3Wrapper()
    wrapper._model = SimpleNamespace(encode=lambda *_args, **_kwargs: {"lexical_weights": [{}]})
    assert wrapper.encode(["research document"]).model_name == "hash"


def test_valid_dense_batch_preserves_bge_identity_and_values():
    rows = [[0.5] * 1024, [0.25] * 1024]
    wrapper = _BGEM3Wrapper()
    wrapper._model = SimpleNamespace(encode=lambda *_args, **_kwargs: {
        "dense_vecs": rows, "lexical_weights": [{"1": 1.0}, {"2": 0.5}],
    })
    result = wrapper.encode(["first document", "second document"])
    assert result.model_name == "bge-m3"
    assert result.dense == rows
    assert result.sparse[1].weights == {"2": 0.5}
