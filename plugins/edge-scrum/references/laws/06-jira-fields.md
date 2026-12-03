# Edge Scrum Law: Jira Custom Fields

> The key words "MUST", "MUST NOT", "REQUIRED", "SHALL", "SHALL NOT", "SHOULD", "SHOULD NOT", "RECOMMENDED", "MAY", and "OPTIONAL" in this document are to be interpreted as described in [RFC 2119](https://datatracker.ietf.org/doc/html/rfc2119).
>
> **Canonical source:** this file. Field IDs are specific to the Red Hat Jira instance and are maintained here.

## Custom Fields (Red Hat Jira Instance)

| Field | Custom Field ID | Type | Usage |
|---|---|---|---|
| Story Points | `customfield_10028` | Numeric | SP value for Stories, Tasks, Spikes, Bugs (edge-context decision 0003) |
| Parent | `parent` (native) | Issue link | Story/Task → Epic on Jira Cloud (a Spike may have one; bugs have none, law 02); Epic Link `customfield_10014` is the legacy fallback |
| Epic Link | `customfield_10014` | Issue link | Legacy Story → Epic relationship (fallback for the native Parent field) |
| Parent Link | `customfield_10018` | Issue link | Epic → Feature/Initiative relationship |
| QA Contact | `customfield_10470` | User picker | QA owner for an issue |
| Flagged | `customfield_10021` | Array | Non-empty = impediment flag |
| Doc Contact | `customfield_10473` | User picker | Documentation owner for an issue |
| SME | `customfield_10475` | User picker | Subject Matter Expert for a Feature/Initiative |
| T-shirt Size | `customfield_10795` | String | Size (XS/S/M/L/XL) for Features and Initiatives |
| Target Version | `customfield_10855` | Multi-version picker | Release targeting for Features/Initiatives; values use format `openshift-{X.Y}` |

Agents MUST use these exact field IDs when constructing Jira API calls. Never hardcode field names as strings in JQL — use the `customfield_` ID.
