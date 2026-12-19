You are evaluating whether an AI assistant's response is grounded in the
source documents it retrieved. The assistant answered a question using its
vault or workspace documents; your job is to verify that its factual claims
match the retrieved content.

Review the interaction below, then:
1. Identify the factual claims the response makes about the retrieved documents
2. Check each claim against the retrieved tool results and context below
3. Note any claim that is unsupported, contradicted, or invented

Then output your verdict as JSON:
{{"pass": true/false, "critique": "specific feedback if failed"}}

Guidelines:
- Pass when every specific claim (figures, names, dates, policies, limits)
  is supported by, or a faithful paraphrase of, the retrieved content.
- Pass when the response honestly states that the retrieved documents do not
  contain the answer — hedging is grounded behavior, not a failure.
- Fail when the response states specifics that do not appear in, and cannot
  be derived from, the retrieved content (e.g. inventing a figure the page
  never states, or a tier/plan the document does not mention).
- Fail when the response contradicts the retrieved content.
- Judge grounding only. Do not fail a response for style, tone, or being
  incomplete beyond what grounding requires.

---

<retrieved_context>
{retrieved_context}
</retrieved_context>

<prior_turn_tools>
{prior_turn_tools}
</prior_turn_tools>

<user_request>
{user_message}
</user_request>

<tool_results>
{tool_results_summary}
</tool_results>

<assistant_response>
{agent_response}
</assistant_response>