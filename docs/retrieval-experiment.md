# Retrieval experiment

Measured on 2026-12-08 using synthetic event logs only. The corpus spans
eight projects. Each size has five age bands, 20 exact questions and
10 English and Chinese paraphrases. Every question names one relevant
original record. Files contain repeated background text plus planted
details. An index hit is verified by reopening its event at the saved
position and comparing the text and record identity.

## Methods

- The bounded normalized substring scan follows log recency.
- The FTS5 trigram index, which Wippen used at the time, ranks exact phrase
  matches by BM25. Since 2026-12-31 it indexes
  [single characters](../bench/recall_upgrade.md).
- Multilingual E5 Small uses mean-pooled, L2-normalized 384-dimensional
  vectors and exact cosine ranking in a local matrix.
- Hybrid adds reciprocal ranks from the first ten verified BM25 and vector
  results, with a denominator offset of 60. It performs no reranking.

## Measured results

Local Apple Silicon run with Python 3.13, SQLite 3.49.1 and ONNX Runtime
1.32.0. Network access was denied for the measurement. Precision uses the
number of verified hits actually returned, and a query with no results
contributes no returned hits. Zero in the table denotes no returned hits for
that entire group, or no relevant hits.

| Method | Exact R@1/@5/@10 | Exact precision | Paraphrase R@1/@5/@10 | Paraphrase precision |
| --- | --- | --- | --- | --- |
| Scan, 1,000 sessions | 20% / 20% / 20% | 100% / 100% / 100% | 0% / 0% / 0% | 0% / 0% / 0% |
| BM25 | 100% / 100% / 100% | 100% / 100% / 100% | 0% / 0% / 0% | 0% / 0% / 0% |
| Embeddings | 100% / 100% / 100% | 100% / 20% / 10% | 100% / 100% / 100% | 100% / 20% / 10% |
| Hybrid | 100% / 100% / 100% | 100% / 20% / 10% | 100% / 100% / 100% | 100% / 20% / 10% |

Results were identical at 10 and 100 sessions except that substring
recall for exact questions was 100% at every cutoff. The index size includes
the SQLite file or the vector matrix and its record mapping. Latency is the
median of 30 queries, including verification and, for vector methods, local
query encoding. Builds exclude model loading.

| Sessions | Records | Scan ms | BM25 ms | Vector ms | Hybrid ms | BM25 build / size | Vector build / size |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 10 | 480 | 12.76 | 0.56 | 2.06 | 2.69 | 0.020 s / 0.89 MiB | 0.680 s / 0.73 MiB |
| 100 | 4,530 | 126.99 | 2.41 | 2.32 | 4.81 | 0.197 s / 9.87 MiB | 0.670 s / 6.87 MiB |
| 1,000 | 45,030 | 346.53 | 19.85 | 4.16 | 24.20 | 2.180 s / 87.46 MiB | 0.769 s / 68.30 MiB |

## Interpretation

Keep indexed lexical retrieval for exact details. The semantic methods
recovered paraphrases in this fixture. The hybrid added latency and showed
no recall gain over embeddings alone. Each corpus had only 75 unique
passages, so deduplicated encoding made the vector index unusually cheap to
build. The single-positive labels also penalize every other retrieved
record. Before deciding to ship semantic search, use a more varied
benchmark with distractors, multiple relevant records and many distinct
passages across projects.

## Repeat locally

Use Python 3.13 in a separate virtual environment. The model card lists the
base model under MIT. The experiment uses the public generic CPU int8
export by Xenova at `761b726dd34fb83930e26aab4e9ac3899aa1fa78`; the
byte-identical mirror documents MIT for the same weights. No model files
are included in Wippen. [Base model, checked 2026-12-08](https://huggingface.co/intfloat/multilingual-e5-small) ·
[Export](https://huggingface.co/Xenova/multilingual-e5-small/tree/761b726dd34fb83930e26aab4e9ac3899aa1fa78) ·
[Licence and checksums](https://huggingface.co/ChatPanel/multilingual-e5-small).

```sh
python3.13 -m venv /tmp/wippen-retrieval-env
/tmp/wippen-retrieval-env/bin/python -m pip install -r bench/retrieval/requirements.txt
mkdir -p /tmp/wippen-e5
base=https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78
curl -fL "$base/tokenizer.json" -o /tmp/wippen-e5/tokenizer.json
curl -fL "$base/onnx/model_quantized.onnx" -o /tmp/wippen-e5/model_quantized.onnx
/tmp/wippen-retrieval-env/bin/python -m bench.retrieval.compare --model-dir /tmp/wippen-e5
```

The measured model SHA-256 was
`f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193`
and the tokenizer SHA-256 was
`0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39`.
Only the initial artifact installation uses the network.

## Optional API comparison

First generate and inspect the request and estimate. The measured fixture
exports 201 distinct synthetic passages and questions, totaling 33,898
UTF-8 bytes. An upper estimate using a byte per token is USD 0.000678 at
the standard `text-embedding-3-small` rate of USD 0.02 per million input
tokens. This is an estimate before any request. [OpenAI pricing, checked 2026-12-08](https://developers.openai.com/api/docs/models/text-embedding-3-small).

```sh
/tmp/wippen-retrieval-env/bin/python -m bench.retrieval.compare --quote-api /tmp/wippen-embedding-request.json
```

If you approve that spend, submit the inspected JSON with an existing
authorized API key. Only synthetic passages and questions leave the
machine. Session IDs, filenames used to verify the hits, and labels stay
local. Keep the response from the exact request, as its indexes identify
the input strings. [Embeddings API](https://platform.openai.com/docs/api-reference/embeddings/create).

```sh
curl -fSs https://api.openai.com/v1/embeddings \
  -H "Authorization: Bearer $OPENAI_API_KEY" -H 'Content-Type: application/json' \
  --data-binary @/tmp/wippen-embedding-request.json -o /tmp/wippen-embedding-response.json
/tmp/wippen-retrieval-env/bin/python -m bench.retrieval.compare --api-response /tmp/wippen-embedding-response.json
```

The API response replay measures local ranking and verification. Measure
the HTTP request separately if comparing API latency. The API step was
not executed for this report.
