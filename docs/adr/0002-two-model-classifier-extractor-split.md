# Jev for classification, DeepSeek Flash for extraction — split by capability, not cost

Jev (TypeSafe's System One model) answers a typed Noul question to decide whether an event contains a train or plane leg; DeepSeek Flash (a text LLM on OpenRouter) turns the event's free text into structured legs. This split is not an optimisation: Jev is a decision model that returns typed values with calibrated probabilities and cannot generate text, so extraction is structurally a text-model job. The two steps therefore need two providers and two keys — TypeSafe for Jev, OpenRouter for DeepSeek Flash.
