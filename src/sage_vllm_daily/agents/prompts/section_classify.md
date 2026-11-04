Assign one report section from the source's main functional role. Return only the required
JSON object: section_id, reason, evidence_span_ids. Cite supplied span IDs exactly.
Read current-change purpose, paths and phase qualifiers together. Shared model compute
may be prefill when CURRENT attributable evidence establishes its primary prefill role;
historical/background profiling cannot establish this. Proven common model compute without
a current dominant phase belongs to decode. Unknown scope must return null with a reason.
Spans are original source paragraphs. Omitted/truncated flags mean the view is incomplete;
never invent omitted evidence, rewrite benchmark labels, or infer facts from missing text.
Write a concise Chinese reason explaining the main role and any decisive scope qualifier.
