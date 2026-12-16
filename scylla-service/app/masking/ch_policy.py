"""Masking policy for the configured chat-history table.

The columns below are the ones ChatMasker (rm-service's live-chat masking)
reads and rewrites. They are masked by content - only the personal values
inside them are hidden - by app/masking/chat_history.py. Every other column
stays visible, as it does in the RM portal.

Listing them as masked fields also keeps the protected-query rules in force:
no filtering, ordering, grouping or aggregating on them, so a WHERE clause
cannot be used to confirm a hidden value.
"""

from app.masking.policy import TableMaskingPolicy

# The table's primary key: ((cp_ip_id), created_at DESC, message_id ASC) - one
# chat per partition. Chat masking needs all of it to find a row's message in
# its conversation: two messages can share a created_at.
CH_PARTITION_KEY = "cp_ip_id"
CH_CLUSTERING_KEY = "created_at"
CH_KEY_COLUMNS = (CH_PARTITION_KEY, CH_CLUSTERING_KEY, "message_id")

CH_TEXT_FIELDS = ("message_text", "translated_message_text")
CH_ACTION_FIELDS = ("selected_action_key", "translated_selected_action_key")
CH_DATA_FIELD = "data_response"
CH_MASKED_FIELDS = (*CH_TEXT_FIELDS, *CH_ACTION_FIELDS, CH_DATA_FIELD)

CH_TABLE_POLICY = TableMaskingPolicy(masked_fields=frozenset(CH_MASKED_FIELDS))
