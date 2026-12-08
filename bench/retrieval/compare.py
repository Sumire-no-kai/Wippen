"""Compare lexical and embedding retrieval on generated session logs only."""

import argparse
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from bench.retrieval.fixtures import make_logs
from wippen.core.memory_privacy import redact_memory
from wippen.tools.recall import fold, record_text
from wippen.tools.recall_index import INDEX_NAME, search_index
from wippen.tools.recall_past import search_past

REFERENCE = re.compile(r"^Session ([0-9a-f]{32}), sequence (\d+)$", re.MULTILINE)
K = (1, 5, 10)


@dataclass(frozen=True)
class Record:
    path: Path
    sequence: int
    offset: int
    text: str

    @property
    def key(self):
        return self.path.stem, self.sequence

    def verified(self):
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            row = json.loads(stream.readline())
        return ((row["session_id"], row["sequence"]) == self.key
                and record_text(row, tool_output=False) == self.text)


def read_corpus(path):
    result = {}
    for log in sorted(path.parent.glob("*.jsonl")):
        if log == path:
            continue
        with log.open("rb") as stream:
            while line := stream.readline():
                row = json.loads(line)
                if text := record_text(row, tool_output=False):
                    record = Record(log, row["sequence"], stream.tell() - len(line), text)
                    result[record.key] = record
    return result


def l2(matrix):
    return matrix / np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-12)


class LocalE5:
    def __init__(self, directory):
        import onnxruntime
        from tokenizers import Tokenizer

        onnxruntime.disable_telemetry_events()
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = onnxruntime.InferenceSession(str(directory / "model_quantized.onnx"),
                                                   sess_options=options, providers=["CPUExecutionProvider"])

    def encode(self, texts):
        vectors = []
        for start in range(0, len(texts), 16):
            encodings = self.tokenizer.encode_batch(texts[start:start + 16])
            ids = np.asarray([encoding.ids for encoding in encodings], dtype=np.int64)
            mask = np.asarray([encoding.attention_mask for encoding in encodings], dtype=np.int64)
            tensors = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
            (hidden,) = self.session.run(["last_hidden_state"], {key.name: tensors[key.name]
                                                                 for key in self.session.get_inputs()})
            usable = mask[..., None]
            vectors.append((hidden * usable).sum(axis=1) / usable.sum(axis=1))
        return l2(np.concatenate(vectors).astype(np.float32))


def reciprocal_rank(left, right):
    scores = defaultdict(float)
    for order in (left, right):
        for rank, key in enumerate(order, 1):
            scores[key] += 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))[:max(K)]


def refs(result, corpus):
    if result is None:
        raise RuntimeError("The retrieval comparison requires SQLite FTS5 trigram support.")
    keys = [(identifier, int(sequence)) for identifier, sequence in REFERENCE.findall(result)]
    return [key for key in dict.fromkeys(keys) if key in corpus and corpus[key].verified()][:max(K)]


def measure(root, current, corpus, questions, encode):
    query_time = defaultdict(list)
    groups = defaultdict(list)

    build = perf_counter()
    search_index(current, "unmatched warmup phrase", None, scrub=redact_memory)
    fts_build = perf_counter() - build

    build = perf_counter()
    keys = list(corpus)
    passages = ["passage: " + corpus[key].text for key in keys]
    unique = list(dict.fromkeys(passages))
    encoded = dict(zip(unique, encode(unique), strict=True))
    matrix = np.asarray([encoded[passage] for passage in passages], dtype=np.float32)
    vector_file = root / "vectors.npy"
    np.save(vector_file, matrix)
    reference_file = root / "vector-records.json"
    reference_file.write_text(json.dumps([(corpus[key].path.name, key[1], corpus[key].offset) for key in keys]))
    vector_build = perf_counter() - build

    for question in questions:
        folded = fold(question.query)
        start = perf_counter()
        scan = refs(search_past(current, folded, None, scope="all"), corpus)
        scan_time = perf_counter() - start

        start = perf_counter()
        fts = refs(search_index(current, folded, None, scrub=redact_memory), corpus)
        fts_time = perf_counter() - start

        start = perf_counter()
        query = encode(["query: " + question.query])[0]
        scores = matrix @ query
        # Break equal scores consistently in record order.
        ranks = np.argsort(-scores, kind="stable")
        vector = []
        for rank in ranks:
            key = keys[rank]
            if corpus[key].verified():
                vector.append(key)
                if len(vector) == max(K):
                    break
        vector_time = perf_counter() - start

        start = perf_counter()
        hybrid = [key for key in reciprocal_rank(fts, vector) if corpus[key].verified()]
        hybrid_time = fts_time + vector_time + perf_counter() - start
        relevant = question.session_id, question.sequence
        for method, candidates, duration in (
            ("scan", scan, scan_time), ("bm25", fts, fts_time), ("embeddings", vector, vector_time),
            ("hybrid", hybrid, hybrid_time),
        ):
            query_time[method].append(duration * 1_000)
            groups[method, question.kind].append([
                (int(relevant in candidates[:k]), len(candidates[:k])) for k in K
            ])

    metrics = {}
    for (method, kind), rows in groups.items():
        hits, returned = zip(*(tuple(map(sum, zip(*by_k))) for by_k in zip(*rows)))
        metrics.setdefault(method, {})[kind] = {
            "recall": [round(h / len(rows), 3) for h in hits],
            "precision": [round(h / n, 3) if n else 0 for h, n in zip(hits, returned)],
            "returned": list(returned),
        }
    return {
        "records": len(keys), "unique_passages": len(unique), "questions": len(questions),
        "build_seconds": {"bm25": fts_build, "embeddings": vector_build},
        "index_bytes": {"bm25": (root / INDEX_NAME).stat().st_size,
                        "embeddings": vector_file.stat().st_size + reference_file.stat().st_size},
        "median_query_ms": {method: median(times) for method, times in query_time.items()},
        "metrics_at_1_5_10": metrics,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--model-dir", type=Path)
    mode.add_argument("--quote-api", type=Path, metavar="REQUEST_JSON")
    mode.add_argument("--api-response", type=Path, metavar="RESPONSE_JSON")
    options = parser.parse_args()
    with TemporaryDirectory(prefix="wippen-retrieval-") as directory:
        root = Path(directory)
        experiments = []
        for size in (10, 100, 1_000):
            current, questions = make_logs(root / str(size), size)
            experiments.append((size, current, read_corpus(current), questions))
        if options.quote_api or options.api_response:
            texts = sorted({text for _, _, corpus, questions in experiments for text in (
                *("passage: " + row.text for row in corpus.values()), *("query: " + item.query for item in questions),
            )})
            if options.quote_api:
                bound = sum(len(text.encode("utf-8")) for text in texts)
                options.quote_api.write_text(json.dumps({"model": "text-embedding-3-small", "input": texts},
                                                        ensure_ascii=False), encoding="utf-8")
                print(f"{len(texts)} unique synthetic strings, {bound:,} UTF-8 bytes. "
                      f"At USD 0.02 per million tokens, the byte-based estimate is at most USD {bound * .02 / 1e6:.6f}.")
                return
            results = json.loads(options.api_response.read_text(encoding="utf-8"))["data"]
            if sorted(row["index"] for row in results) != list(range(len(texts))):
                parser.error("Use a response to the exact request emitted by --quote-api.")
            vectors = l2(np.asarray([row["embedding"] for row in sorted(results, key=lambda row: row["index"])],
                                    dtype=np.float32))
            mapped = dict(zip(texts, vectors, strict=True))
            encode = lambda values: np.asarray([mapped[value] for value in values])
        else:
            encode = LocalE5(options.model_dir).encode
        for size, current, corpus, questions in experiments:
            print(json.dumps({"sessions": size, **measure(current.parent, current, corpus, questions, encode)}))


if __name__ == "__main__":
    main()
