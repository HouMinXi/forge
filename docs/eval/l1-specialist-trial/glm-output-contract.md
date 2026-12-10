# GLM reply preflight for a new trial

The prior prompt-only run is not reclassified. For a new run, use
`glm_reply.request_body(settings, messages)` before freezing and hashing
each actual request. Use it for every arm with the same settings. It
sends JSON object mode and explicitly requests low reasoning effort. Keep
the completion ceiling unchanged during a high/low comparison.

After saving the raw reply, pass its bytes and the expected model to
`glm_reply.parse_response`. Store its `InvalidReply` reason in the receipt
and do not score that slot. In particular, `output_limit` takes precedence
over JSON parsing. The decoder does not remove fences, interpret reasoning
as content, or accept duplicate keys, extra fields, or contradictory results.

Start with a synthetic route smoke, not another blind batch. Dry-run:

```sh
python3 -B docs/eval/l1-specialist-trial/glm_reply.py --endpoint "$GLM_COMPLETIONS_URL"
```

With the intended route credential already in `SEVENTHY_GLM_API_KEY`, add
`--send` for exactly one logical POST, with no retries or redirects.
Use `--effort high` for a separate control at the same token ceiling.
No original trial evidence or answer key enters the smoke. Output is
limited to the result code and numeric token counts. Exit 2 means the
route did not pass the smoke. A successful sample shows a compatible
reply, not that the relay enforces JSON mode, honors the effort setting,
or can complete the real review workload. Do not resume an old plan
under the new request settings.

See the [GLM-5.3 effort levels](https://docs.z.ai/guides/llm/glm-5.3) and
[Chat Completion API](https://docs.z.ai/api-reference/llm/chat-completion).
These describe the upstream API, not the behavior of a particular relay.
