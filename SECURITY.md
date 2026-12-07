# Security

Keep the web service on loopback and use a trusted SSH connection or a local
HTTPS reverse proxy for remote administration. The MQTT broker, receivers and
their clients are part of the trusted installation. Limit the broker account
to the required topics. Configure the broker and any reverse proxy on a
trusted network, and keep credentials in restricted service configuration.

Treat your database, backups, browser cookies, broadcast IDs and precise
telemetry as private. Redact them from reports. Report vulnerabilities
privately through GitHub's security advisory feature if it is enabled.
