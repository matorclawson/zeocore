bump: patch

`dir(zeo_core.integrations.core)` lists `get_global_registry` and
`load_integrations` again, so introspection and tab completion show them although
they are now imported lazily.
