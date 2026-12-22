# Measurement boundaries

The README figures are historical measurements of the custom adapter from which
Symbroute was packaged. They are not new timing measurements of a clean install.

The dataset had 331 source files, 2,899 vectors and 6,664 edges. Seven queries were
fixed before the comparison. The API had one CPU and 768MiB RAM; the embedding
service had two CPUs. Server-local latency used an independent client container,
warmed HTTP connections, alternating Python/Rust endpoint order and twenty
repetitions per query. Exact lookup bypassed the model; fresh semantic calls
explicitly bypassed the query-vector cache.

Payload counts used tiktoken 0.14.0, o200k_base, tool text only. rg filenames and
all matching lines used preselected keyword patterns, not an LLM planning loop.
Files-only output projected the same matched nodes as brief output and omitted
nodes without source paths. Thus a smaller output is not evidence of equal
exhaustiveness, and a cached query is not evidence of cheaper LLM inference.

Private source paths, queries, production infrastructure details and raw dataset
artifacts are deliberately excluded from this public release. To reproduce an
end-to-end comparison, use your own permitted source tree and record the full
sequence of searches, file reads and final-answer quality for both workflows.
