package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/pkg/gincommon"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/pkg/problem"
	"github.com/gin-gonic/gin"
)

// runHTTPServe starts a minimal gincommon-based HTTP server exercising the pair-2 contract:
// /health (unauthenticated), /whoami (protected — returns the parsed RequestContext), and
// /call-other (protected — propagates headers to --peer and returns what it got back, used for
// the cross-service trace-continuity check), and /problem-extensions and /problem-field-codes (protected — a 409 problem
// with RFC 9457 extension members, gincommon v2.1+, compared byte for byte with Python's). This is the Go side of the pair-2 interop test;
// pair 2's header-validation rules live in gincommon's unexported internal/core/domain package
// and can only be exercised this way (via the real HTTP surface), not called directly.
func runHTTPServe(args []string) error {
	fs := flag.NewFlagSet("http-serve", flag.ContinueOnError)
	port := fs.String("port", "8081", "port to listen on")
	peer := fs.String("peer", "", "base URL of a peer service for /call-other to propagate to")
	if err := fs.Parse(args); err != nil {
		return err
	}

	gin.SetMode(gin.ReleaseMode)
	r := gin.New()

	cfg := gincommon.Config{ServiceName: "go-probe"}
	r.Use(gincommon.ObservabilityMiddlewares(cfg)...)

	r.GET("/health", gincommon.HealthHandler())

	// For the frontend SDK's ts-probe (pair 4): the problem scenarios of problem-bodies under
	// /errors, and an unprotected /echo reporting the correlation and identity headers received.
	r.Any("/errors/*path", gin.WrapH(http.StripPrefix("/errors", problemEngine(cfg))))
	r.GET("/echo", echoHeaders)

	protected := r.Group("/")
	protected.Use(gincommon.ProtectedMiddlewares(cfg)...)

	protected.GET("/whoami", func(c *gin.Context) {
		rc, ok := gincommon.RequestContext(c)
		if !ok {
			c.JSON(http.StatusInternalServerError, gin.H{"error": "no RequestContext bound"})
			return
		}
		c.JSON(http.StatusOK, gin.H{
			"language":  "go",
			"tenant_id": rc.TenantID,
			"user_id":   rc.UserID,
			"roles":     rc.Roles,
			"trace_id":  rc.TraceID,
			"client_ip": rc.ClientIP,
		})
	})

	// The same problem python-probe's /problem-extensions raises: extensions set one at a time
	// and as a map, out of order, plus names that collide with standard members (dropped).
	protected.GET("/problem-extensions", func(c *gin.Context) {
		gincommon.AbortWithProblem(c, problem.NewConflictError("The tenant was modified concurrently.").
			WithCode("VERSION_CONFLICT").
			WithExtension("record_version", 7).
			WithExtensions(map[string]any{
				"active_workflows": []string{"wf-1", "wf-2"},
				"Zeta":             true,
				"status":           200,
				"traceId":          "forged",
				"TenantID":         "other-tenant",
				"bad-name":         1,
			}))
	})

	// The same problem python-probe's /problem-field-codes raises: a validation-failed problem
	// whose field errors carry an optional machine-readable code (gincommon v2.8+).
	protected.GET("/problem-field-codes", func(c *gin.Context) {
		gincommon.AbortWithProblem(c, problem.NewValidationError(
			problem.FieldError{Field: "flows[0]", Message: "is invalid", Code: "DUPLICATE_SEQUENCE_FLOW"},
			problem.FieldError{Field: "name", Message: "is required"},
		))
	})

	// The same strict body python-probe's /problem-binding binds: the problem for a body of the
	// wrong top-level type and for field names a client made very long (gincommon v2.13+).
	protected.POST("/problem-binding", func(c *gin.Context) {
		var body struct {
			Name string `json:"name"`
		}
		if err := gincommon.StrictShouldBindJSON(c, &body); err != nil {
			gincommon.AbortWithProblem(c, err)
			return
		}
		c.JSON(http.StatusOK, body)
	})

	protected.GET("/call-other", func(c *gin.Context) {
		if *peer == "" {
			c.JSON(http.StatusInternalServerError, gin.H{"error": "no --peer configured"})
			return
		}
		req, err := http.NewRequestWithContext(c.Request.Context(), http.MethodGet, *peer+"/whoami", nil)
		if err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		gincommon.PropagateHeaders(c, req)
		// The peer's /whoami is protected, so forward the verified identity too.
		// gincommon v1.4.0 limits PropagateHeaders to trace context + request ID
		// (identity moved to the opt-in PropagateIdentityHeaders); setting the
		// headers from the RequestContext works against both v1.3 (main) and v1.4.
		if rc, ok := gincommon.RequestContext(c); ok {
			req.Header.Set("x-user-id", rc.UserID)
			req.Header.Set("x-tenant-id", rc.TenantID)
			if len(rc.Roles) > 0 {
				req.Header.Set("x-tenant-roles", strings.Join(rc.Roles, ","))
			}
		}

		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			c.JSON(http.StatusBadGateway, gin.H{"error": err.Error()})
			return
		}
		defer resp.Body.Close()
		body, err := io.ReadAll(resp.Body)
		if err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		var peerBody map[string]any
		if err := json.Unmarshal(body, &peerBody); err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": "peer returned non-JSON: " + err.Error()})
			return
		}
		c.JSON(http.StatusOK, gin.H{
			"language":      "go",
			"own_trace_id":  func() string { rc, _ := gincommon.RequestContext(c); return rc.TraceID }(),
			"peer_response": peerBody,
			"peer_status":   resp.StatusCode,
		})
	})

	fmt.Fprintf(os.Stderr, "go-probe http-serve listening on :%s (peer=%q)\n", *port, *peer)
	return r.Run(":" + *port)
}

// identityHeaders are the headers only the gateway may set (gincommon's three plus IAM's
// ingress strip-list, with x-auth-time: AuthZ Enrichment injects it when the token has auth_time,
// AE-49); /echo reports any that reached the service.
var identityHeaders = []string{"x-user-id", "x-tenant-id", "x-tenant-roles", "x-departments", "x-plan", "x-feature-flags", "x-residency-mode", "x-auth-time"}

// echoHeaders reports what the caller sent: the traceparent's trace id, x-request-id,
// x-session-id, whether an Authorization header came, and any identity header that arrived.
func echoHeaders(c *gin.Context) {
	present := []string{}
	for _, h := range identityHeaders {
		if c.GetHeader(h) != "" {
			present = append(present, h)
		}
	}
	c.JSON(http.StatusOK, gin.H{
		"language":          "go",
		"traceparent":       c.GetHeader("traceparent"),
		"received_trace_id": problem.TraceIDFromTraceparent(c.GetHeader("traceparent")),
		"x_request_id":      c.GetHeader("x-request-id"),
		"x_session_id":      c.GetHeader("x-session-id"),
		"authorization":     c.GetHeader("Authorization") != "",
		"identity_headers":  present,
	})
}
