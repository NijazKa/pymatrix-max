# PyMax 2.5.0 for the reviewed Matrix bridge

Source: https://github.com/MaxApiTeam/PyMax/releases/tag/v2.5.0
The upstream MIT license is included in LICENSE.

The upstream tree replaces the historical 2.3.1 vendor with selected 2.4.0 changes.
Three bridge compatibility patches are retained:

- `types/domain/attachments/video.py`: retain dynamic path-to-CDN host mappings,
  relative URLs and FAILOVER_HOSTS handling after the upstream MP4 quality selector.
  Preserve upstream optional preview_data and external-video behavior.
- `types/domain/message.py`: retain reference-only REPLY/FORWARD dictionaries as
  a fallback. Complete modern links are still parsed into upstream typed models.
- `dispatch/mapping.py`: accept Command.EVENT alongside Command.REQUEST for
  event resolution and mapping, as in the supplied production vendor.

The contact-without-ID fix, photo upload URL formats, numeric reaction IDs,
LOGIN2/fingerprint support, user metadata tolerance, reconnect handling and
SQLite session migration come from upstream 2.5.0. Historical temporary debug
logging that printed auth responses or full video payloads is not carried over.

The bridge adapter supplies the recommended VersionCatalog app version and
matching build/fingerprint while retaining the existing account device IDs,
device name and OS. It disables automatic token-triggered SMS reauthorization:
revoked tokens continue through the bridge's existing Matrix error notification.
