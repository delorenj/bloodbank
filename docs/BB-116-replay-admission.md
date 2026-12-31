# BB-116 replay admission: candidate limitations

Gateway route refusals persist the complete pre-start failure alongside the
rejection state before publication. A legacy non-feedback rejection with a
queued fact but no saved closure is ambiguous: older versions could have sent
its deterministic failure already. It is withheld for owner reconciliation;
reconstructing it from the current registry would mutate a possible fact.
Retained original failure envelopes, or reliable publication/non-publication
proof for each affected command, are required to decide how to recover them.
Feedback closure records retain their existing separate outbox protocol.

Fleet causal skip IDs remain defined by operation and causation ID. A pin
created by an intermediate release cannot prove an older producer did not
publish the same ID without attribution. This candidate withholds **all**
causal skip publication and surfaces the admission error on the skipped item;
the workflow item still proceeds. This protects fact identity but also
suppresses genuinely new causal skip events. It is an operational blocker,
not a complete cutover implementation. The Fleet owner must establish a
reliable per-fact admission boundary with retained publication evidence or a
verified source-delivery cutover that excludes every old replay, before
re-enabling these facts. Current timestamps and new pins do not prove either.
Noncausal skips remain fresh facts with paired attribution.

Do not activate this candidate until its gateway/feedback behavior and Fleet
availability implications are independently reviewed and the failed existing
Fleet tests are resolved. External session enrichment remains under its own
owner. Legacy schema compatibility and historical facts must be preserved.
