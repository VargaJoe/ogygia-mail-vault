"""Keep accepted storage handles alive until a synchronous endpoint finishes."""
from functools import wraps
from inspect import iscoroutinefunction

from fastapi.routing import APIRoute

from .vault_runtime import vault_runtime


class VaultRequestRoute(APIRoute):
    def get_route_handler(self):
        endpoint = self.dependant.call
        if endpoint is not None and not iscoroutinefunction(endpoint):
            @wraps(endpoint)
            def worker(*args, **kwargs):
                # An HTTP disconnect/cancellation may finish the middleware
                # while an AnyIO worker still runs. Its lease must end here,
                # after storage work, rather than in the outer request task.
                handles = []
                token = vault_runtime.request_handles.set(handles)
                try:
                    return endpoint(*args, **kwargs)
                finally:
                    try:
                        vault_runtime.release(handles)
                    finally:
                        vault_runtime.request_handles.reset(token)

            # FastAPI has already resolved annotations and dependencies from
            # the original endpoint; only execution is wrapped.
            self.dependant.call = worker
        return super().get_route_handler()
