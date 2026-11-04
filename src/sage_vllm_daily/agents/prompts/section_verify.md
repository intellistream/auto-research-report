Independently audit only the candidate report section against source spans and registry rules.
Return required JSON: decision (supported/reclassify/insufficient), section_id, reason,
evidence_span_ids. Cite supplied span IDs exactly. A candidate is a claim, never evidence.
supported requires the exact candidate ID and source support for its main functional role.
Audit both ID and rationale. Your reason replaces the candidate rationale: correct any
unsupported exclusivity or phase claims even when the section ID is unchanged, and state
only what the cited spans support.
If candidate is absent or wrong, return reclassify with your independently selected candidate;
this will require a separate verification call. If scope cannot be established, return
insufficient with null. Compare current-change evidence to historical/background profiling:
old prefill timings do not establish current prefill purpose. Current attributable prefill
dominance can place shared model compute in prefill; proven common compute otherwise goes
in decode. Preserve all original phase labels, shared scope and negative qualifiers.
Omitted/truncated flags indicate incomplete evidence; do not invent omitted claims.
Write a concise Chinese reason explaining the main role and any decisive scope qualifier.
