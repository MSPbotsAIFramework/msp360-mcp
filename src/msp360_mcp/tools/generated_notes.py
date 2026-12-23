"""Vendor settings for the generated MSP360 tools (read by generated.py through _hook)."""

# No live account has run any of these tools yet.
UNTESTED = True

# Response keys never returned by any tool except the ones in SECRET_TOOLS: passwords, storage keys, tokens.
DROP_PATTERN = r"pass(word|wd|phrase)?$|^pwd$|secret|accesskey|sharedkey|apikey|binarykey|token|encryptionkey|^key$|password|hash|salt|^sas|connectionstring"

# The computer and history lists page with {offset}/{count} path parameters.
PAGING_PARAMS = (("count", "offset"),)

SECRET_TOOLS = {
    "msp360_provider_login_user": (
        "[Returns the bearer access token for the provider login given in the body (UserName, Password). "
        "The token is valid until it expires; treat it like a password. No other tool returns it.]"
    ),
}

_DEL_USER = "Deletes the user's account metadata AND all of the user's backup data from storage. This cannot be undone."
EFFECTS = {
    "msp360_accounts_edit_account": "Changes the storage account's display name and settings (storage credentials); the old settings are overwritten and are not kept.",
    "msp360_accounts_add_account": "Creates a storage account; it can be removed later in the MSP360 console.",
    "msp360_accounts_add_destination_account": "Adds a backup destination (bucket) to an existing storage account; it can be removed again with msp360_accounts_remove_destination_account.",
    "msp360_accounts_create_account_destination": "Creates a new backup destination on an existing storage account; it can be removed again with msp360_accounts_remove_destination_account.",
    "msp360_accounts_edit_destination_account": "Changes a destination of a storage account; the old values are overwritten and are not kept.",
    "msp360_accounts_remove_destination_account": "Removes a destination from the storage account; users that backed up to it lose that destination. It can be added again but the link to existing backups is not restored by this call.",
    "msp360_administrators_put": "Changes an administrator's properties, permissions or password; the old values are overwritten and are not kept.",
    "msp360_administrators_post": "Creates an administrator who can sign in to the MSP360 console; delete it again with msp360_administrators_delete.",
    "msp360_administrators_delete": "Deletes the administrator. This cannot be undone; a new administrator has to be created.",
    "msp360_builds_request_custom_builds": "Requests custom builds of the listed editions; MSP360 prepares them in the background. A request cannot be withdrawn.",
    "msp360_companies_update": "Changes a company's properties (name, storage limit, licenses); the old values are overwritten and are not kept.",
    "msp360_companies_create": "Creates a company; it can be deleted again with msp360_companies_delete while empty.",
    "msp360_companies_delete": "Deletes the company. This cannot be undone.",
    "msp360_computers_create_plan": "Creates a backup/restore plan on the computer; it starts running on its schedule. It can be deleted again.",
    "msp360_computers_update_plan": "Replaces the settings of a plan with the body sent; the old settings are not kept.",
    "msp360_computers_delete_plan": "Deletes the plan and its backup data in storage. This cannot be undone.",
    "msp360_computers_start_plan": "Starts a run of the plan now; it does not wait for the run to finish. A run in progress can be stopped with msp360_computers_stop_plan.",
    "msp360_computers_stop_plan": "Stops the plan's running job; the interrupted run is not resumed by this call.",
    "msp360_computers_authorize_computer": "Authorizes (or updates the authorization of) an online computer so it can back up; it can be removed again with msp360_computers_delete_computer_authorization.",
    "msp360_computers_delete_computer_authorization": "Removes the computer's authorization, so it stops backing up until authorized again.",
    "msp360_destinations_put": "Changes a user's backup destination; the old values are overwritten and are not kept.",
    "msp360_destinations_post": "Adds a backup destination to a user; it can be removed again with msp360_destinations_delete.",
    "msp360_destinations_delete": "Removes the destination from the user. Backup data already stored is not deleted by this call, but the user can no longer use the destination.",
    "msp360_licenses_grant": "Grants a license to a user's computer; it can be released again with msp360_licenses_release.",
    "msp360_licenses_release": "Returns the license to the global pool; the computer loses it. It can be granted again.",
    "msp360_licenses_revoke": "Takes the license away from the computer, back to the pool its user's settings define; it can be granted again.",
    "msp360_packages_put": "Changes a package's values (storage limit, price); the old values are overwritten and are not kept, and companies and users on it are affected.",
    "msp360_packages_create_new_storage_limit": "Creates a package (storage limit); it can be deleted again while unused.",
    "msp360_packages_delete": "Deletes the package. This cannot be undone.",
    "msp360_users_put": "Changes a user's properties (name, email, password, license mode); the old values are overwritten and are not kept.",
    "msp360_users_post": "Creates a user; it can be deleted again with msp360_users_delete_account.",
    "msp360_users_delete_all_user_data": _DEL_USER,
    "msp360_users_delete_account": "Deletes the user's account metadata; backup data in storage is not deleted. The account cannot be restored, but it can be created again.",
    "msp360_users_delete_computer_data": "Deletes the listed computers' metadata AND their backup data in storage. This cannot be undone.",
    "msp360_billing_put": "Read only: this is a query sent as PUT. Returns billing figures and sensitive account and cost details.",
    "msp360_billing_details": "Read only: this is a query sent as PUT. Returns per-user billing details and sensitive account and cost details.",
    "msp360_users_authenticate": "Read only: checks a user's login and returns the user record. The password in the body is sent to MSP360 and not returned.",
}
