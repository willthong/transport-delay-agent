# Events are journeys with many legs; only rail and flight legs are polled in v1

An event is parsed into a list of legs, and the agent spawns one poller per pollable leg — rail or flight — rather than one per event. Underground, bus, tram, and walking legs are recorded but not polled; TfL is a deliberate v1 exclusion because it is a separate free API and doubles the poller surface. A single-leg event reuses the calendar event's own times when a leg's times are absent; in a multi-leg event, a leg with no explicit times is marked unpollable.
