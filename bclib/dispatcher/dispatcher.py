"""Dispatcher Implementation for BasisCore Edge

Provides unified message dispatching with integrated dependency injection, routing,
and multi-protocol listener management (HTTP, WebSocket, TCP, RabbitMQ).

Features:
    - Unified dispatcher architecture with composition-based listeners
    - Automatic dependency injection for handlers
    - Pattern-based routing with URL parameter extraction
    - Multiple context type support (RESTful, Web, WebSocket, Socket, RabbitMQ)
    - Service lifetime management (singleton, scoped, transient)
    - Dynamic handler registration/unregistration with router rebuild
    - Background task execution support
    - WebSocket session management integration
    - Cache decorator support
    - Static file serving

Example:
    ```python
    from bclib import edge
    
    # Create dispatcher from options
    app = edge.from_options({
        "http": "localhost:8080",
        "router": "restful"
    })
    
    # Register services
    app.service_provider.add_singleton(ILogger, ConsoleLogger)
    app.service_provider.add_scoped(IDatabase, PostgresDatabase)
    
    # Register handlers with DI
    @app.restful_handler("api/users/:id")
    async def get_user(context: RESTfulContext, logger: ILogger, db: IDatabase):
        user_id = context.url_segments['id']
        logger.log(f"Fetching user {user_id}")
        return db.get_user(user_id)
    
    # Start listening
    app.listening()
    ```
"""
import asyncio
import html
import inspect
import signal
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Optional, Type

from bclib.dispatcher.lifecycle import Lifecycle
from bclib.cache import CacheFactory, CacheManager
from bclib.context.context import Context
from bclib.options.app_options import AppOptions
from bclib.utility import DictEx

if TYPE_CHECKING:
    from bclib.context.context_factory import ContextFactory

from bclib.di import (IHostedService, InjectionPlan, IServiceContainer,
                      IServiceProvider)
from bclib.exception import HandlerNotFoundErr, ShortCircuitErr
from bclib.listener import (ICmsBaseMessage, IListener, IResponseBaseMessage,
                            Message)
from bclib.logger.ilogger import ILogger
from bclib.predicate import Predicate
from bclib.utility.static_file_handler import StaticFileHandler
from bclib.utility.http_base_data_name import HttpBaseDataName
from bclib.utility.http_base_data_type import HttpBaseDataType
from bclib.utility.http_mime_types import HttpMimeTypes
from bclib.utility.http_status_codes import HttpStatusCodes
from bclib.utility.response_types import ResponseTypes

from .callback_info import CallbackInfo
from .idispatcher import IDispatcher
from .imessage_handler import IMessageHandler


class Dispatcher(IDispatcher, IMessageHandler, IHostedService):
    """Unified dispatcher for request handling with dependency injection

    Provides flexible routing for different context types with automatic service
    resolution and handler registration. Supports HTTP, WebSocket, TCP, and RabbitMQ
    protocols through composition-based listener architecture.

    Attributes:
        name (str): Dispatcher name from configuration

    Example:
        ```python
        from bclib import edge

        # Create and configure dispatcher
        app = edge.from_options({"http": "localhost:8080"})
        app.service_provider.add_singleton(ILogger, ConsoleLogger)

        # Register handler with DI
        @app.restful_handler("api/users/:id")
        async def get_user(context: RESTfulContext, logger: ILogger):
            return {"id": context.url_segments['id']}

        app.listening()
        ```
    """

    def __init__(self,
                 service_provider: IServiceProvider,
                 service_container: IServiceContainer,
                 logger: ILogger['Dispatcher'],
                 options: AppOptions,
                 loop: asyncio.AbstractEventLoop):
        """Initialize dispatcher with injected dependencies

        Args:
            service_provider (IServiceProvider): DI container with registered services
            options (AppOptions): Application configuration dict (host.json)
            logger (ILogService): Logging service for dispatcher operations
            loop (asyncio.AbstractEventLoop): Event loop for async task execution
            listener_factory (IListenerFactory): Factory for creating protocol listeners

        Note:
            WebSocket session manager is initialized with 30s heartbeat interval.
            Listeners are loaded lazily in initialize_task_async() method.
        """
        self.__logger = logger
        self.__options = options
        self.__look_up: dict[Type, list[CallbackInfo]] = dict()
        self.__service_provider = service_provider
        self.__service_container = service_container
        cache_options = self.__options.get('cache')
        if cache_options is not None and not isinstance(cache_options, DictEx):
            cache_options = DictEx(cache_options)
        # Event loop should already be registered in ServiceProvider by edge.from_options
        self.__event_loop = loop
        self.__cache_manager = CacheFactory.create(
            cache_options, self.__event_loop)
        self.__shutdown_requested = False
        self.__shutdown_event = asyncio.Event()
        self.__lifecycle = Lifecycle(options, logger)

        self.name = self.__options.get('name')

        # Store listener factory for lazy loading in initialize_task
        self.__listeners: list[IListener] = []

        # Initialize ContextFactory - it handles all routing logic
        self.__context_factory: 'ContextFactory' = None
        # self.__context_factory =  ContextFactory(
        #     dispatcher=self,
        #     options=options,
        #     lookup=self.__look_up
        # )

    @property
    def service_provider(self) -> IServiceProvider:
        """Get the root service provider (DI container)

        Returns:
            IServiceProvider: The root DI container with all registered services
        """
        return self.__service_provider

    # Properties for IDispatcher interface
    @property
    def options(self) -> AppOptions:
        """Get application configuration options

        Returns:
            AppOptions: Application configuration dict (host.json content)
        """
        return self.__options

    @property
    def cache_manager(self) -> 'CacheManager':
        """Get cache manager for result caching

        Returns:
            CacheManager: Cache manager instance for storing handler results
        """
        return self.__cache_manager

    def register_handler(
        self,
        context_type: Type['Context'],
        handler: Callable,
        predicates: Optional[list[Predicate]] = None
    ) -> 'Dispatcher':
        """Register a handler for a specific context type without using decorators

        Args:
            context_type (Type[Context]): Context type (RESTfulContext, SocketContext, etc.)
            handler (Callable): Handler function (sync or async)
            predicates (list[Predicate], optional): List of predicates for routing. Defaults to None.

        Returns:
            Dispatcher: Self for method chaining

        Raises:
            ValueError: If context_type is not supported

        Example:
            ```python
            def my_handler(context: RESTfulContext, logger: ILogger):
                return {"message": "Hello"}

            dispatcher.register_handler(
                RESTfulContext,
                my_handler,
                [dispatcher.url("api/hello")]
            )
            ```
        """
        if predicates is None:
            predicates = []

        # Import context types at runtime to avoid circular imports
        from bclib.context import (ClientSourceContext,
                                   ClientSourceMemberContext, HttpContext,
                                   RabbitContext, RESTfulContext,
                                   ServerSourceContext,
                                   ServerSourceMemberContext, WebSocketContext)

        # Map context types to their decorator methods
        decorator_map = {
            RESTfulContext: self.restful_handler,
            HttpContext: self.web_handler,
            WebSocketContext: self.websocket_handler,
            ClientSourceContext: self.client_source_handler,
            ClientSourceMemberContext: self.client_source_member_handler,
            ServerSourceContext: self.server_source_handler,
            ServerSourceMemberContext: self.server_source_member_handler,
            RabbitContext: self.rabbit_handler,
        }

        # Get appropriate decorator
        decorator = decorator_map.get(context_type)
        if decorator is None:
            raise ValueError(f"Unsupported context type: {context_type}")

        # Apply decorator to handler
        decorator(*predicates)(handler)

        # Rebuild router if auto-generated
        self.__context_factory.rebuild_router()

        return self

    def unregister_handler(
        self,
        context_type: Type['Context'],
        handler: Optional[Callable]
    ) -> 'Dispatcher':
        """Unregister handler(s) for a specific context type

        Args:
            context_type (Type[Context]): Context type (RESTfulContext, SocketContext, etc.)
            handler (Callable): Specific handler to remove. If None, removes all handlers
                for this context type.

        Returns:
            Dispatcher: Self for method chaining

        Note:
            Automatically rebuilds the router after handler removal

        Example:
            ```python
            # Remove specific handler
            dispatcher.unregister_handler(RESTfulContext, my_handler)

            # Remove all handlers for context type
            dispatcher.unregister_handler(RESTfulContext)
            ```
        """
        handlers = self._get_context_lookup(context_type)

        if handler is None:
            # Remove all handlers for this context type
            handlers.clear()
        else:
            # Remove specific handler using CallbackInfo's matches_handler method
            handlers[:] = [
                callback_info for callback_info in handlers
                if not callback_info.matches_handler(handler)
            ]

        # Rebuild router if auto-generated
        self.__context_factory.rebuild_router()

        return self

    @staticmethod
    def _normalize_handler_route(route, predicates):
        """Allow first arg to be a route string or a Predicate (legacy style)."""
        extra = list(predicates)
        if route is None or isinstance(route, str):
            return route, extra
        if isinstance(route, Predicate):
            extra.insert(0, route)
            return None, extra
        raise TypeError(
            f"route must be str or Predicate, got {type(route).__name__}"
        )

    def restful_handler(
        self,
        route: Optional[str | Predicate] = None,
        *predicates: Predicate,
        method: Optional[str | list[str]] = None,
    ):
        """
        Decorator for RESTful handler with automatic DI

        Context parameter is now optional - handler can choose to:
        - Accept context: def handler(context: RESTfulContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: RESTfulContext, logger: ILogger)

        Args:
            route: Optional URL route pattern (str) or a Predicate (legacy style)
            *predicates: Additional Predicate objects for request matching
            method: Optional HTTP method filter - string or list (keyword-only)

        Example:
            ```python
            @app.restful_handler("users/:id", method="GET")
            def get_user(context: RESTfulContext):
                return {"user_id": context.url_segments['id']}

            @app.restful_handler("posts/:id", app.has_value("context.query.filter"), method="GET")
            def get_filtered_post(context: RESTfulContext):
                return {"post_id": context.url_segments['id']}

            @app.restful_handler(app.url(":id"), app.callback(check_id))
            def by_id(context: RESTfulContext):
                return {"id": context.url_segments['id']}
            ```
        """
        from bclib.context import RESTfulContext
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(restful_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(restful_handler_fn)

            @wraps(restful_handler_fn)
            async def wrapper(context: RESTfulContext):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = {**(context.url_segments or {}),
                              **(context.query or {})}
                action_result = await injection_plan.execute_async(
                    context.services, self.__event_loop, **kwargs)
                return None if action_result is None else context.generate_response(action_result)

            self._get_context_lookup(RESTfulContext)\
                .append(CallbackInfo(combined_predicates, wrapper))
            return restful_handler_fn
        return _decorator

    def web_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for legacy web request handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: HttpContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: HttpContext, logger: ILogger)

        Args:
            route: Optional URL route pattern as first argument (e.g., "page/:id", "static/assets")
            method: Optional HTTP method filter - single string ("get", "post") or list (["GET", "POST"])
            *predicates: Variable number of Predicate objects for additional request matching rules

        Example:
            ```python
            # Using route as first argument
            @app.web_handler("about")
            def about_page(context: HttpContext):
                return "<h1>About Us</h1>"

            # Using route and single method
            @app.web_handler("contact", method="post")
            def submit_contact(context: HttpContext):
                return "<h1>Thank you!</h1>"

            # Using multiple methods as array
            @app.web_handler("form", method=["GET", "POST"])
            def form_handler(context: HttpContext):
                return "<h1>Form Page</h1>"

            # Using route with additional predicates
            @app.web_handler("admin/:section", method="GET", app.has_value("context.query.token"))
            def admin_panel(context: HttpContext):
                return f"<h1>Admin: {context.url_segments['section']}</h1>"

            # No route, just predicates
            @app.web_handler(predicates=[app.callback(check_auth)])
            def protected_page(context: HttpContext):
                return "<h1>Protected</h1>"
            ```
        """
        from bclib.context import HttpContext
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(web_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(web_handler_fn)

            @wraps(web_handler_fn)
            async def wrapper(context: HttpContext):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = context.url_segments if context.url_segments else {}
                action_result = await injection_plan.execute_async(context.services, self.__event_loop, **kwargs)
                return None if action_result is None else context.generate_response(action_result)

            self._get_context_lookup(HttpContext)\
                .append(CallbackInfo(combined_predicates, wrapper))
            return web_handler_fn
        return _decorator

    def websocket_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for WebSocket handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: WebSocketSession)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: WebSocketSession, logger: ILogger)

        Args:
            route: Optional URL route pattern (e.g., "ws/chat/:room")
            method: Optional HTTP method filter for WebSocket upgrade request
            *predicates: Variable number of Predicate objects for additional matching rules
        """
        from bclib.context import WebSocketContext
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(websocket_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(websocket_handler_fn)

            @wraps(websocket_handler_fn)
            async def wrapper(context: WebSocketContext):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = context.url_segments if context.url_segments else {}
                return await injection_plan.execute_async(context.services, self.__event_loop, **kwargs)

            self._get_context_lookup(WebSocketContext)\
                .append(CallbackInfo(combined_predicates, wrapper))
            return websocket_handler_fn
        return _decorator

    def client_source_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for client source handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: ClientSourceContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: ClientSourceContext, logger: ILogger)

        Args:
            route: Optional URL route pattern (e.g., "data/users/:id")
            method: Optional HTTP method filter
            *predicates: Variable number of Predicate objects for additional matching rules
        """
        from bclib.context import (ClientSourceContext,
                                   ClientSourceMemberContext)
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(client_source_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(client_source_handler_fn)

            @wraps(client_source_handler_fn)
            async def wrapper(context):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = context.url_segments if context.url_segments else {}
                data = await injection_plan.execute_async(context.services, self.__event_loop, **kwargs)
                result_set = list()
                if data is not None:
                    for member in context.command.member:
                        member_context = ClientSourceMemberContext(
                            context, data, member)
                        dispatch_result = await self.dispatch_async(member_context)
                        result = {
                            "options": {
                                "tableName": member_context.table_name,
                                "keyFieldName": member_context.key_field_name,
                                "statusFieldName": member_context.status_field_name,
                                "mergeType": member_context.merge_type.value,
                                "columnNames": member_context.column_names,
                            },
                            "data": dispatch_result
                        }
                        if member_context.extra is not None:
                            result["options"]["extra"] = member_context.extra
                        result_set.append(result)
                    ret_val = {
                        "setting": {
                            "keepalive": False,
                        },
                        "sources": result_set
                    }
                    return context.generate_response(ret_val)
                else:
                    return None

            self._get_context_lookup(ClientSourceContext)\
                .append(CallbackInfo(combined_predicates, wrapper))

            return client_source_handler_fn
        return _decorator

    def client_source_member_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for client source member handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: ClientSourceMemberContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: ClientSourceMemberContext, logger: ILogger)

        Args:
            route: Optional URL route pattern
            method: Optional HTTP method filter
            *predicates: Variable number of Predicate objects for additional matching rules
        """
        from bclib.context import ClientSourceMemberContext
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(client_source_member_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(client_source_member_handler_fn)

            @wraps(client_source_member_handler_fn)
            async def wrapper(context: ClientSourceMemberContext):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = context.url_segments if context.url_segments else {}
                return await injection_plan.execute_async(context.services, self.__event_loop, **kwargs)

            self._get_context_lookup(ClientSourceMemberContext)\
                .append(CallbackInfo(combined_predicates, wrapper))
            return client_source_member_handler_fn
        return _decorator

    def server_source_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for server source handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: ServerSourceContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: ServerSourceContext, logger: ILogger)

        Args:
            route: Optional URL route pattern
            method: Optional HTTP method filter
            *predicates: Variable number of Predicate objects for additional matching rules
        """
        from bclib.context import (ServerSourceContext,
                                   ServerSourceMemberContext)
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(server_source_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(server_source_handler_fn)

            @wraps(server_source_handler_fn)
            async def wrapper(context: ServerSourceContext):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = context.url_segments if context.url_segments else {}
                data = await injection_plan.execute_async(context.services, self.__event_loop, **kwargs)
                result_set = list()
                if data is not None:
                    for member in context.command.member:
                        member_context = ServerSourceMemberContext(
                            context, data, member)
                        dispatch_result = await self.dispatch_async(member_context)
                        result = {
                            "options": {
                                "tableName": member_context.table_name,
                                "keyFieldName": member_context.key_field_name,
                                "statusFieldName": member_context.status_field_name,
                                "mergeType": member_context.merge_type.value,
                                "columnNames": member_context.column_names,
                            },
                            "data": dispatch_result
                        }
                        result_set.append(result)
                    ret_val = {
                        "setting": {
                            "keepalive": False,
                        },
                        "sources": result_set
                    }
                    return context.generate_response(ret_val)
                else:
                    return None

            self._get_context_lookup(ServerSourceContext)\
                .append(CallbackInfo(combined_predicates, wrapper))

            return server_source_handler_fn
        return _decorator

    def server_source_member_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for server source member handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: ServerSourceMemberContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: ServerSourceMemberContext, logger: ILogger)

        Args:
            route: Optional URL route pattern
            method: Optional HTTP method filter
            *predicates: Variable number of Predicate objects for additional matching rules
        """
        from bclib.context import ServerSourceMemberContext
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(server_source_member_handler_fn: Callable):
            # ✨ Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(server_source_member_handler_fn)

            @wraps(server_source_member_handler_fn)
            async def wrapper(context):
                # Execute pre-compiled plan (fast - no reflection)
                kwargs = {}
                if injection_plan.has_value_parameters:
                    kwargs = context.url_segments if context.url_segments else {}
                return await injection_plan.execute_async(context.services, self.__event_loop, **kwargs)

            self._get_context_lookup(ServerSourceMemberContext)\
                .append(CallbackInfo(combined_predicates, wrapper))
            return server_source_member_handler_fn
        return _decorator

    def rabbit_handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Decorator for RabbitMQ message handler with automatic DI

        Context parameter is optional - handler can choose to:
        - Accept context: def handler(context: RabbitContext)
        - Skip context and use only services: def handler(logger: ILogger)
        - Mix both: def handler(context: RabbitContext, logger: ILogger)

        Args:
            route: Optional URL route pattern
            method: Optional HTTP method filter
            *predicates: Variable number of Predicate objects for additional matching rules
        """
        from bclib.context import RabbitContext
        from bclib.predicate import PredicateHelper

        route_str, extra = self._normalize_handler_route(route, predicates)
        combined_predicates = PredicateHelper.build_predicates(
            route_str,
            method,
            *extra
        )

        def _decorator(rabbit_handler_fn: Callable):
            # Pre-compile injection plan at decoration time (once)
            injection_plan = InjectionPlan(rabbit_handler_fn)

            @wraps(rabbit_handler_fn)
            async def wrapper(context: RabbitContext):
                return await injection_plan.execute_async(context.services, self.__event_loop)

            self._get_context_lookup(RabbitContext)\
                .append(CallbackInfo(combined_predicates, wrapper))

            return rabbit_handler_fn
        return _decorator

    def handler(self, route: Optional[str | Predicate] = None, *predicates: Predicate, method: Optional[str | list[str]] = None):
        """
        Universal handler decorator that automatically determines the action type based on handler's context parameter

        This decorator inspects the handler's signature to find the context type parameter and automatically
        routes to the appropriate specific handler decorator (web_handler, restful_handler, websocket_handler, etc.).

        Example:
            ```python
            # Automatically uses restful_handler because context is RESTfulContext
            @app.handler("users/:id", method="GET")
            def get_user(context: RESTfulContext):
                return {"user_id": context.url_segments['id']}

            # Automatically uses web_handler because context is HttpContext
            @app.handler("home", method="GET")
            def home_page(context: HttpContext):
                return "<h1>Home Page</h1>"

            # Automatically uses websocket_handler because context is WebSocketContext
            @app.handler("ws/chat/:room")
            async def chat_handler(context: WebSocketContext):
                await context.send_text(f"Welcome to room {context.url_segments['room']}")

            # Works without context parameter too (inspects other type hints)
            @app.handler("api/data")
            def get_data():
                return {"data": "value"}
            ```

        Note:
            The decorator determines the action type by inspecting the handler's type hints.
            If no context type is found, it defaults to restful_handler.
        """
        from typing import get_type_hints

        from bclib.context import (ClientSourceContext,
                                   ClientSourceMemberContext, HttpContext,
                                   RabbitContext, RESTfulContext,
                                   ServerSourceContext,
                                   ServerSourceMemberContext, WebSocketContext)

        def _universal_decorator(handler: Callable):
            # Inspect handler to determine context type
            try:
                type_hints = get_type_hints(handler)
                context_type = None

                # Check all parameters for a context type
                for param_name, param_type in type_hints.items():
                    if param_type in (HttpContext, RESTfulContext, WebSocketContext,
                                      ClientSourceContext, ClientSourceMemberContext,
                                      ServerSourceContext, ServerSourceMemberContext,
                                      RabbitContext):
                        context_type = param_type
                        break

                # If no context type found in parameters, check handler name
                if context_type is None:
                    handler_name = handler.__name__.lower()

                    # Map context keywords to context types
                    if 'http' in handler_name or 'web' in handler_name:
                        context_type = HttpContext
                    elif 'restful' in handler_name or 'rest' in handler_name or 'api' in handler_name:
                        context_type = RESTfulContext
                    elif 'websocket' in handler_name or 'ws' in handler_name:
                        context_type = WebSocketContext
                    elif 'clientsourcemember' in handler_name:
                        context_type = ClientSourceMemberContext
                    elif 'clientsource' in handler_name:
                        context_type = ClientSourceContext
                    elif 'serversourcemember' in handler_name:
                        context_type = ServerSourceMemberContext
                    elif 'serversource' in handler_name:
                        context_type = ServerSourceContext
                    elif 'rabbit' in handler_name or 'mq' in handler_name:
                        context_type = RabbitContext

                # Route to appropriate decorator based on context type
                if context_type == HttpContext:
                    return self.web_handler(route, *predicates, method=method)(handler)
                elif context_type == RESTfulContext:
                    return self.restful_handler(route, *predicates, method=method)(handler)
                elif context_type == WebSocketContext:
                    return self.websocket_handler(route, *predicates, method=method)(handler)
                elif context_type == ClientSourceContext:
                    return self.client_source_handler(route, *predicates, method=method)(handler)
                elif context_type == ClientSourceMemberContext:
                    return self.client_source_member_handler(route, *predicates, method=method)(handler)
                elif context_type == ServerSourceContext:
                    return self.server_source_handler(route, *predicates, method=method)(handler)
                elif context_type == ServerSourceMemberContext:
                    return self.server_source_member_handler(route, *predicates, method=method)(handler)
                elif context_type == RabbitContext:
                    return self.rabbit_handler(route, *predicates, method=method)(handler)
                else:
                    # Default to restful_handler if no context type found
                    return self.restful_handler(route, *predicates, method=method)(handler)

            except Exception:
                # If type hint inspection fails, default to restful_handler
                return self.restful_handler(route, *predicates, method=method)(handler)

        return _universal_decorator

    def _get_context_lookup(self, key: Type) -> 'list[CallbackInfo]':
        """Get or create callback info list for context type

        Args:
            key (Type): Context type class

        Returns:
            list[CallbackInfo]: List of registered callbacks for this context type
        """

        ret_val: None
        if key in self.__look_up:
            ret_val = self.__look_up[key]
        else:
            ret_val = list()
            self.__look_up[key] = ret_val
        return ret_val

    async def dispatch_async(self, context: 'Context') -> dict:
        """Dispatch context and get result from related action method"""

        result: Any = None
        context_type = type(context)
        try:
            items = self._get_context_lookup(context_type)
            for item in items:
                result = await item.try_execute_async(context)
                if result is not None:
                    break
            else:
                raise HandlerNotFoundErr(context_type.__name__)
        except HandlerNotFoundErr as ex:
            # Unmatched URLs (e.g. scanners) are routine: no traceback
            self.__logger.warning(f"Error in dispatch_async {ex}")
            result = context.generate_error_response(ex)
        except Exception as ex:
            self.__logger.error(f"Error in dispatch_async {ex}", exc_info=True)
            result = context.generate_error_response(ex)
        return result

    def dispatch_in_background(self, context: 'Context') -> asyncio.Future:
        """Dispatch context in background"""

        return self.__event_loop.create_task(self.dispatch_async(context))

    async def on_message_receive_async(self, message: Message) -> None:
        """Process received message and dispatch to appropriate handler

        This is the main entry point for listeners to send messages to the dispatcher.
        The method processes the message, dispatches it to the appropriate handler,
        and sets the response on the message object if it implements IResponseBaseMessage.

        Args:
            message: The message to process

        Note:
            This method does not return anything. For messages that implement
            IResponseBaseMessage, the response is set directly on the message object
            via message.set_response_async().
        """
        try:
            context = self.__context_factory.create_context(message)
            response = await self.dispatch_async(context)
            if isinstance(message, IResponseBaseMessage):
                await message.set_response_async(response)
        except Exception as ex:
            self.__logger.error(
                f"Error in process received message {ex}", exc_info=True)
            # A caller that waits for a reply (such as the BasisCore web server over TCP)
            # must get one; closing the connection silently surfaces on its side as an
            # unrelated error. Reply with an error page when possible, otherwise re-raise.
            if not await self.__try_send_error_response_async(message, ex):
                raise ex

    async def __try_send_error_response_async(self, message: Message, exception: Exception) -> bool:
        """Send a CMS error response for a message that failed before a context could reply

        Returns:
            bool: True if an error response was sent
        """
        if not isinstance(message, IResponseBaseMessage):
            return False
        try:
            cms_object = message.cms_object if isinstance(message, ICmsBaseMessage) else None
            request_cms = cms_object.get(HttpBaseDataType.CMS) if isinstance(cms_object, dict) else None
            response_cms = dict(request_cms) if isinstance(request_cms, dict) else {}
            response_cms[HttpBaseDataType.CMS] = {
                HttpBaseDataName.WEB_SERVER: {
                    HttpBaseDataName.INDEX: ResponseTypes.RENDERED,
                    HttpBaseDataName.HEADER_CODE: exception.status_code
                    if isinstance(exception, ShortCircuitErr) else HttpStatusCodes.INTERNAL_SERVER_ERROR,
                    HttpBaseDataName.MIME: HttpMimeTypes.HTML,
                },
                HttpBaseDataName.CONTENT: html.escape(
                    f"Edge could not process the request: {type(exception).__name__}: {exception}"),
            }
            await message.set_response_async(response_cms)
            return True
        except Exception as send_ex:
            self.__logger.error(
                f"Error in sending error response {send_ex}", exc_info=True)
            return False

    def run_in_background(self, callback: 'Callable|Coroutine', *args: Any) -> asyncio.Future:
        """Execute function or coroutine in background

        Args:
            callback (Callable | Coroutine): Function or coroutine to execute
            *args (Any): Arguments to pass to callback

        Returns:
            asyncio.Future: Future object representing the background execution
        """
        if inspect.iscoroutinefunction(callback):
            return self.__event_loop.create_task(callback(*args))
        else:
            return self.__event_loop.run_in_executor(None, callback, *args)

    def add_listener(self, listener: IListener):
        """Add a listener to the dispatcher

        Args:
            listener (IListener): Listener instance implementing IListener interface
                (HttpListener, TcpListener, RabbitListener, etc.)

        Note:
            Listeners are initialized when initialize_task_async() is called
        """
        self.__listeners.append(listener)

    async def initialize_task_async(self):
        """Initialize all listeners and tasks

        Loads listeners from factory and initializes them. This includes HTTP, WebSocket,
        TCP, and RabbitMQ listeners based on application configuration.

        Note:
            - Ensures router is built before listeners start
            - Initializes hosted services at startup
            - Lazily loads listeners from factory on first call
            - Initializes endpoint listener if configured
            - Called automatically by listening() method
        """
        from bclib.context.context_factory import ContextFactory
        self.__context_factory = self.service_provider.create_instance(
            ContextFactory, lookup=self.__look_up)
        # Ensure router is ready before server starts
        self.__context_factory.rebuild_router()

        # Start cache signalers (they need the running event loop)
        self.__cache_manager.start()

        # Initialize all hosted services (async)
        await self.__service_container.initialize_hosted_services_async()

        # Load listeners from factory if not already loaded
        from bclib.listener.listener_factory import IListenerFactory
        listener_factory = self.__service_provider.get_service(
            IListenerFactory)
        if not self.__listeners:
            self.__listeners = listener_factory.load_listeners()

        # Initialize all listeners (HTTP, Socket, Rabbit, etc.)
        for listener in self.__listeners:
            if self.__lifecycle.timeout is not None and hasattr(listener, "shutdown_timeout"):
                listener.shutdown_timeout = self.__lifecycle.timeout
            listener.initialize_task()
        await self.__lifecycle.start(self.__listeners)

    def request_shutdown(self) -> None:
        """Request the same orderly stop as SIGTERM, also from a worker thread."""
        self.__event_loop.call_soon_threadsafe(self.__shutdown_event.set)

    def listening(self):
        """Start listening for incoming requests

        Registers SIGTERM and SIGINT handlers for graceful shutdown, initializes all
        listeners and hosted services, then blocks until the application is stopped.

        Note:
            - Graceful shutdown: stops hosted services before cancelling tasks
            - Event loop is always closed on exit
        """

        def handle_shutdown(sig, frame):
            """Signal handler for graceful shutdown"""
            if not self.__shutdown_requested:
                self.__shutdown_requested = True
                self.__logger.info(
                    f"Received signal {sig}, initiating graceful shutdown...")
                # Schedule shutdown on the event loop instead of stopping immediately
                self.request_shutdown()

        # Register signal handlers for graceful shutdown
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, handle_shutdown)

        async def shutdown_waiter():
            """Wait for shutdown signal and perform graceful cleanup"""
            await self.__shutdown_event.wait()
            self.__logger.info("Shutdown signal received, cleaning up...")

            try:
                # Keep dependencies alive until in-flight handlers finish.
                await self.__lifecycle.drain(self.__listeners)
                # 1. Stop hosted services
                self.__logger.info("Stopping hosted services...")
                await self.__service_container.stop_hosted_services_async()

                # 2. Close all listeners
                self.__logger.info("Closing listeners...")
                close_tasks = []
                for listener in self.__listeners:
                    if hasattr(listener, 'close_async'):
                        close_tasks.append(listener.close_async())

                if close_tasks:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(
                                *close_tasks, return_exceptions=True),
                            timeout=3.0
                        )
                    except asyncio.TimeoutError:
                        self.__logger.warning(
                            "Listener close operations timed out")
                    except Exception as e:
                        self.__logger.error(f"Error closing listeners: {e}")

                await self.__lifecycle.close()

                # 3. Cancel all remaining tasks (except this one)
                self.__logger.info("Cancelling remaining tasks...")
                tasks = [t for t in asyncio.all_tasks(loop=self.__event_loop)
                         if t is not asyncio.current_task() and not t.done()]

                for task in tasks:
                    task.cancel()

                # 4. Wait for tasks to complete cancellation
                if tasks:
                    self.__logger.info(
                        f"Waiting for {len(tasks)} tasks to complete...")
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*tasks, return_exceptions=True),
                            timeout=5.0
                        )
                    except asyncio.TimeoutError:
                        self.__logger.warning(
                            "Some tasks did not complete within timeout")
                    except Exception as e:
                        self.__logger.error(
                            f"Error during task cancellation: {e}")

                self.__logger.info("Shutdown complete")

            except Exception as e:
                self.__logger.error(f"Error during graceful shutdown: {e}")
            finally:
                # Stop the event loop from within
                self.__event_loop.stop()

        try:
            # Initialize all listeners and hosted services
            self.__event_loop.run_until_complete(self.initialize_task_async())

            # Create shutdown waiter task
            self.__event_loop.create_task(shutdown_waiter())

            # Block and run event loop until stopped
            self.__event_loop.run_forever()

        except KeyboardInterrupt:
            self.__logger.info("Keyboard interrupt received, shutting down...")
            self.__shutdown_event.set()
        finally:
            # Close event loop after shutdown is complete
            if not self.__event_loop.is_closed():
                try:
                    # Give event loop a moment to process any final cleanup tasks
                    # This prevents "Task was destroyed but it is pending!" warnings
                    import time
                    time.sleep(0.1)
                    self.__event_loop.close()
                except Exception:
                    pass  # Ignore errors during close

    def add_static_handler(self, handler: StaticFileHandler) -> None:
        """Add static file handler for serving files

        Args:
            handler (StaticFileHandler): Handler instance for static file serving

        Note:
            Registers handler for HttpContext with empty predicates (matches all requests)
        """
        from bclib.context import CmsBaseContext, HttpContext

        async def async_wrapper(context: CmsBaseContext):
            handler_result = await handler.handle(context)
            return None if handler_result is None else context.generate_response(handler_result)

        self._get_context_lookup(HttpContext)\
            .append(CallbackInfo([], async_wrapper))

    def cache(self, life_time: int = 0, key: Optional[str] = None):
        """Decorator to cache function results

        Args:
            life_time: Cache duration in seconds (0 = cache forever until cleared)
            key: Optional cache key (for manual cache clearing)

        Returns:
            Decorator function

        Example:
            ```python
            # Time-based cache (60 seconds)
            @app.cache(life_time=60)
            async def get_data():
                return expensive_operation()

            # Key-based cache (clear manually)
            @app.cache(key="user_data")
            async def get_users():
                return db.query_users()

            # Clear cache by key
            app.cache_manager.clear("user_data")
            ```
        """
        return self.cache_manager.cache_decorator(key, life_time)
