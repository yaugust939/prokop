"""Почтовый контур PROKOP: конфигурация, креды, IMAP/SMTP, сервис, инструменты."""

from prokop.mail.accounts import (
    Account,
    AccountsFile,
    account_names,
    load_accounts_file,
    password_scrubber,
    resolve_account,
)
from prokop.mail.config import (
    MAIL_KEYS,
    MailConfig,
    MailError,
    MailRuntimeError,
    MailUsageError,
    mail_config_from_dict,
    mail_creds_path,
)
from prokop.mail.imap import (
    MailImap,
    build_search_criteria,
    imap_date,
    normalize_uid,
    validate_folder_name,
    validate_search_tokens,
)
from prokop.mail.message import (
    Attachment,
    build_outgoing_message,
    decode_header_value,
    decode_mutf7,
    encode_mutf7,
    extract_body_text,
    list_attachments,
    parse_reply_headers,
    safe_attachment_name,
    validate_address_list,
    validate_header_value,
)
from prokop.mail.service import MailService
from prokop.mail.smtp import send_via_smtp

__all__ = [
    "Account",
    "AccountsFile",
    "Attachment",
    "MAIL_KEYS",
    "MailConfig",
    "MailError",
    "MailImap",
    "MailRuntimeError",
    "MailService",
    "MailUsageError",
    "account_names",
    "build_outgoing_message",
    "build_search_criteria",
    "decode_header_value",
    "decode_mutf7",
    "encode_mutf7",
    "extract_body_text",
    "imap_date",
    "list_attachments",
    "load_accounts_file",
    "mail_config_from_dict",
    "mail_creds_path",
    "normalize_uid",
    "parse_reply_headers",
    "password_scrubber",
    "resolve_account",
    "safe_attachment_name",
    "send_via_smtp",
    "validate_address_list",
    "validate_folder_name",
    "validate_header_value",
    "validate_search_tokens",
]
