# Jev for classification, DeepSeek Flash for extraction — split by capability, not cost

Jev (TypeSafe's System One model) answers a typed Noul question to decide whether an event contains a train or plane leg; DeepSeek Flash (a text LLM on OpenRouter) turns the event's free text into structured legs. This split is not an optimisation: Jev is a decision model that returns typed values with calibrated probabilities and cannot generate text, so extraction is structurally a text-model job. The two steps therefore need two providers and two keys — TypeSafe for Jev, OpenRouter for DeepSeek Flash.

## Amendment: one key, two models

The original decision said the split needs "two providers and two keys". The *capability* split stands —
Jev answers typed Nouls with calibrated probabilities and cannot generate text, so extraction is still a
text model's job — but the **two keys became one**. OpenRouter serves TypeSafe's System One API verbatim at
`POST https://openrouter.ai/api/v1/systemone`, and maps bare model ids such as `jev-latest` into its
`typesafe/` namespace, so the TypeSafe SDK reaches Jev by pointing `base_url` at
`https://openrouter.ai/api` with the OpenRouter key (`OPENROUTER_API_KEY`). `classifier.py` passes exactly
that base URL, and a test pins it.

Consequences worth knowing:

- One credential to obtain, rotate, and fund. The models share a balance, so a 402 takes out classification
  *and* extraction together.
- The failure modes differ per endpoint: `/api/v1/systemone` returning `401`/`404` means the key or the
  endpoint moved, while a failing chat call is a model-slug or credit problem. The runbook splits them.
- If OpenRouter ever drops the endpoint, the escape hatch is the original design: a `TYPESAFE_API_KEY`
  against `https://api.typesafe.ai`. That is a config change in one constructor, not a redesign.
