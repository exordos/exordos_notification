# Routing APNs notifications for multiple apps

Bind each APNs event type to one default template with `content.kind = apns`.
On the receiver, bind each template to an `apns` provider whose `topic` is the
app's Bundle ID. The event's `apns_environment` selects sandbox or production.
The receiver keeps one Apple credential per environment. Verify that it covers
each configured topic before enabling delivery.

For mesh delivery, upgrade the forwarding worker before installing a provider
with the following protocol.

```yaml
protocol:
  kind: notification_relay
  transport: apns_app
  apns_app_id: com.exordos.workspace.desktop
```

Keep the original provider on `transport: apns`. It uses `event_type_uuid` in
the managed APNs upstream configuration. Add `apns_event_types` to that same
configuration for the new provider. These routing fields match the standard
Workspace receiver manifest. Preserve the existing endpoints, authorization,
project and TLS settings.

```json
{
  "event_type_uuid": "7e5ec373-6d60-5c40-a362-3f72ee88f905",
  "apns_event_types": {
    "com.exordos.workspace.desktop": "30815c78-7ba0-58f2-9f2f-c93ab1090442"
  }
}
```

Grant the relay identity create and read permissions for both receiver event
types. The worker caches each route. Restart it after configuration changes
if the platform does not already do so. Missing or invalid mappings and
mappings to the original event type fail with `relay_configuration_error`.
Event parameters cannot override the provider's app selection.

Check each route with a matching device registration. Verify the destination
event type, the receiver's APNs response and the visible banner separately.
Keep device tokens, credentials and message bodies out of logs.
