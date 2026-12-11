#    Copyright 2025 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import uuid as sys_uuid

from gcl_iam import exceptions as iam_exceptions
from gcl_iam.api import controllers as iam_controllers
from restalchemy.api import controllers as ra_controllers
from restalchemy.api import packers
from restalchemy.api import resources
from restalchemy.common import exceptions as ra_exceptions
from restalchemy.dm import filters as dm_filters

from exordos_notification.dm import models
from exordos_notification.user_api.api import versions


class RootController(ra_controllers.Controller):
    """Controller for / endpoint"""

    def filter(self, filters):
        return (versions.API_VERSION_1_0,)


class ApiEndpointController(ra_controllers.RoutesListController):
    """Controller for /v1/ endpoint"""

    __TARGET_PATH__ = "/v1/"


class ManagedResourceController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_notification"


class WorkspaceConfigurationMixin:
    def _uses_workspace_permission(self, action):
        return (
            self._ctx_project_id is not None
            and not self._enforcer.enforce_raw(
                f"exordos_notification.{self.__policy_name__}.{action}"
            )
            and self._enforcer.enforce_raw(
                "exordos_notification.workspace_configuration.manage"
            )
        )

    def _scope_to_project(self, values):
        if "project_id" in values:
            self._force_project_id(values["project_id"])
        else:
            values["project_id"] = self._ctx_project_id


class ProviderPacker(packers.JSONPacker):
    def _parse_value(self, name, value, prop):
        if name != "protocol":
            return super()._parse_value(name, value, prop)
        try:
            if isinstance(value, dict) and (
                "encrypted_access_token" in value
                or (
                    value.get("kind") == models.WorkspaceProtocol.KIND
                    and not isinstance(value.get("access_token"), str)
                )
            ):
                raise ra_exceptions.ValidationErrorException()
            return prop.parse_value(self._req, value)
        except (ValueError, TypeError, ra_exceptions.RestAlchemyException):
            # Kind parsing can include the rejected payload in its error.
            raise ra_exceptions.ValidationErrorException() from None


class ProviderController(WorkspaceConfigurationMixin, ManagedResourceController):
    __policy_name__ = "provider"
    __packer__ = ProviderPacker
    __resource__ = resources.ResourceByRAModel(
        models.Provider, convert_underscore=False
    )

    def _enforce_and_override_project_id_in_kwargs(self, method, kwargs):
        if not self._uses_workspace_permission(method):
            return super()._enforce_and_override_project_id_in_kwargs(method, kwargs)
        self._scope_to_project(kwargs)
        if method != "create":
            kwargs["protocol"] = dm_filters.JSONFields(
                {"kind": models.WorkspaceProtocol.KIND}
            )

    def create(self, **kwargs):
        self._check_workspace_protocol("create", kwargs)
        return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        self._check_workspace_protocol("update", kwargs)
        return super().update(uuid, **kwargs)

    def _check_workspace_protocol(self, action, values):
        if (
            "protocol" in values
            and self._uses_workspace_permission(action)
            and not isinstance(values["protocol"], models.WorkspaceProtocol)
        ):
            raise iam_exceptions.Forbidden()


class CatalogController(ManagedResourceController):
    def _enforce_and_override_project_id_in_kwargs(self, method, kwargs):
        if method == "read" and not self._enforcer.enforce_raw(
            f"exordos_notification.{self.__policy_name__}.read"
        ):
            if self._ctx_project_id is None:
                raise iam_exceptions.Forbidden()
            # Published catalog entries are available across project boundaries.
            kwargs[self.published_field] = dm_filters.EQ(self.published_value)
            return
        return super()._enforce_and_override_project_id_in_kwargs(method, kwargs)


class TemplateController(WorkspaceConfigurationMixin, CatalogController):
    __policy_name__ = "template"
    published_field = "is_default"
    published_value = True
    __resource__ = resources.ResourceByRAModel(
        models.Template, convert_underscore=False
    )

    def _enforce_and_override_project_id_in_kwargs(self, method, kwargs):
        if not self._uses_workspace_permission(method):
            return super()._enforce_and_override_project_id_in_kwargs(method, kwargs)
        self._scope_to_project(kwargs)
        if method in {"update", "delete"}:
            kwargs["content"] = dm_filters.JSONFields(
                {"kind": models.WorkspaceMessageContent.KIND}
            )
            kwargs["is_default"] = dm_filters.EQ(False)

    def get(self, **kwargs):
        # Published templates remain available to project users.
        if self._uses_workspace_permission("read"):
            return self.model.objects.get_one(
                filters=dm_filters.AND(
                    {"uuid": dm_filters.EQ(kwargs["uuid"])},
                    self._workspace_read_scope(),
                )
            )
        return super().get(**kwargs)

    def filter(self, filters, order_by=None):
        if self._uses_workspace_permission("read"):
            return ra_controllers.BaseResourceControllerPaginated.filter(
                self, filters, order_by=order_by
            )
        return super().filter(filters, order_by=order_by)

    def _apply_query_filter(self, filters):
        filters = super()._apply_query_filter(filters)
        if self._uses_workspace_permission("read"):
            return dm_filters.AND(filters, self._workspace_read_scope())
        return filters

    def _workspace_read_scope(self):
        return dm_filters.OR(
            dm_filters.AND({"is_default": dm_filters.EQ(True)}),
            dm_filters.AND(
                {
                    "project_id": dm_filters.EQ(self._ctx_project_id),
                    "content": dm_filters.JSONFields(
                        {"kind": models.WorkspaceMessageContent.KIND}
                    ),
                }
            ),
        )

    def create(self, **kwargs):
        self._check_workspace_template("create", kwargs)
        return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        self._check_workspace_template("update", kwargs)
        return super().update(uuid, **kwargs)

    def _check_workspace_template(self, action, values):
        if self._uses_workspace_permission(action) and (
            values.get("is_default")
            or (
                "content" in values
                and not isinstance(values["content"], models.WorkspaceMessageContent)
            )
        ):
            raise iam_exceptions.Forbidden()


class EventTypeController(CatalogController):
    __policy_name__ = "event_type"
    published_field = "status"
    published_value = "ACTIVE"
    __resource__ = resources.ResourceByRAModel(
        models.EventType, convert_underscore=False
    )


class BindingController(ra_controllers.BaseResourceController):
    __resource__ = resources.ResourceByRAModel(models.Binding, convert_underscore=False)

    def get_autovalues(self):
        info = self.get_context().iam_context.get_introspection_info()
        if info.project_id is None:
            raise iam_exceptions.Forbidden()
        return {
            "project_id": info.project_id,
            "user": sys_uuid.UUID(str(info.user_info.uuid)),
        }

    def get_autofilters(self):
        return {
            name: dm_filters.EQ(value) for name, value in self.get_autovalues().items()
        }


class EventController(ra_controllers.BaseResourceController):
    __resource__ = resources.ResourceByRAModel(models.Event, convert_underscore=False)

    def _authorize(self, event, action):
        self.get_context().iam_context.enforcer.enforce_raw(
            f"exordos_notification.event_type_{event.event_type.uuid}.{action}",
            do_raise=True,
        )

    def create(self, **kwargs):
        event = self.model(**kwargs)
        self._authorize(event, "create")
        event.insert()
        return event

    def get(self, uuid, **kwargs):
        event = super().get(uuid, **kwargs)
        self._authorize(event, "read")
        return event

    def filter(self, filters, order_by=None):
        self.get_context().iam_context.enforcer.enforce_raw(
            "exordos_notification.event.read", do_raise=True
        )
        return super().filter(filters, order_by=order_by)

    def update(self, uuid, **kwargs):
        self._authorize(self.get(uuid), "update")
        return super().update(uuid, **kwargs)

    def delete(self, uuid):
        event = self.get(uuid)
        self._authorize(event, "delete")
        return event.delete()
