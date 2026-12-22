# Agent Architecture

Agent cards and complementary skills are owned by the private
[`dream-agent-skills` catalog](https://github.com/SeayInsights/dream-agent-skills).
Its [agent architecture guide](https://github.com/SeayInsights/dream-agent-skills/blob/main/docs/AGENT_ARCHITECTURE.md)
describes role declarations, skill ownership, generation, and provider projections.

Dream Studio owns the runtime authority and optional adapter integration. Its
review-lane registry remains Studio-owned; when an optional catalog is installed,
Studio can read the corresponding reviewer cards. Studio no longer generates or
ships those cards from local `canonical/agents` content.

The catalog is private and may require GitHub authentication to open these links.
