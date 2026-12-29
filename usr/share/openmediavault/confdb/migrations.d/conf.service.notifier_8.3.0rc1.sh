#!/usr/bin/env dash

set -e

. /etc/default/openmediavault
. /usr/share/openmediavault/scripts/helper-functions

omv_config_add_key "/config/services/notifier" "signincodes" "0"

# These messages were part of "Other" before they got their own event classes.
# Not named 8.3.0, it would run again on the next upgrade and add classes the
# user removed.
for event in zfs hardware jobs fail2ban; do
	xmlstarlet edit -L -P \
		-u "/config/services/notifier/channels/channel/events[contains(concat(',', ., ','), ',unknown,') and not(contains(concat(',', ., ','), ',${event},'))]" \
		-x "concat(., ',${event}')" "${OMV_CONFIG_FILE}"
done

exit 0
