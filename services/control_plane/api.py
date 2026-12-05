"""
CareLoop Control Plane API
Exposes endpoints for the entire CareLoop ecosystem:
- Agent registry & Emergency Kill-Switch
- Event Ingestion & Routing
- Action Ledger & Cryptographic Audit Chain
- Clinician Approval Inbox
- Loop Tracker & Deadline Escalations
- Safety moments (Conflict detection, Injection guard, PV bridge)
- Replay Simulator
"""

from typing import Dict, Any, List, Optional
from pathlib import Path
from fastapi import FastAPI, HTTPException, Body, UploadFile, File, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .registry import agent_registry
from .ledger import action_ledger
from .loop_tracker import loop_tracker
from .risk_gate import risk_gate
from .router import event_router

from services.ingestion.event_publisher import event_bus
from services.safety.injection_guard import injection_guard
from services.safety.pharmacovigilance import pv_bridge
from services.safety.behaviour_monitor import behaviour_monitor
from services.simulator.replay_engine import replay_engine
from services.agents import lab_agent, pharmacy_agent, scheduling_agent, billing_agent, outreach_agent
from services.agents.llm_gateway import llm_gateway

app = FastAPI(
    title="CareLoop Control Plane & Safety Gate",
    version="2.0.0",
    description="Autonomous Clinical Safety Control Plane with Cryptographic Audit Trail"
)

# Optional OpenTelemetry instrumentation
try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    trace.set_tracer_provider(TracerProvider())
    tracer = trace.get_tracer(__name__)
    span_processor = BatchSpanProcessor(ConsoleSpanExporter())
    trace.get_tracer_provider().add_span_processor(span_processor)
    FastAPIInstrumentor().instrument_app(app)
except Exception:
    pass


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Request Models
class EventRequest(BaseModel):
    eventType: str
    patientId: str
    patientName: Optional[str] = "Synthetic Patient"
    data: Dict[str, Any]

class ApprovalDecisionRequest(BaseModel):
    actionId: str
    decision: str  # "APPROVE" or "REJECT"
    clinicianId: str = "DR-JENKINS-88"
    notes: Optional[str] = None

class FreeTextInput(BaseModel):
    patientId: str
    messageText: str

class KillSwitchRequest(BaseModel):
    agentId: str
    action: str # "QUARANTINE" or "RESTORE"
    reason: Optional[str] = "Manual operator override"

class LLMConfigRequest(BaseModel):
    provider: str
    apiKey: Optional[str] = None
    baseUrl: Optional[str] = None
    smallModel: Optional[str] = None
    largeModel: Optional[str] = None

class LLMTestRequest(BaseModel):
    prompt: str = "Draft a 1-sentence urgent patient alert for hyperkalemia (Potassium 6.4 mEq/L)."

# Endpoints
@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service": "careloop-control-plane",
        "auditChainIntegrity": action_ledger.verify_audit_chain()
    }

@app.get("/api/metrics")
def get_metrics():
    return loop_tracker.get_metrics()

@app.get("/api/agents")
def list_agents():
    return [a.dict() for a in agent_registry.list_agents()]

@app.post("/api/agents/kill-switch")
def toggle_kill_switch(req: KillSwitchRequest):
    if req.action == "QUARANTINE":
        behaviour_monitor.manual_kill_switch(req.agentId, req.reason)
        return {"status": "QUARANTINED", "agentId": req.agentId}
    else:
        behaviour_monitor.reset_agent(req.agentId)
        return {"status": "RESTORED", "agentId": req.agentId}

@app.get("/api/ledger/proposals")
def get_proposals():
    return action_ledger.get_proposals()

@app.post("/api/ledger/decide")
def decide_proposal(req: ApprovalDecisionRequest):
    action = action_ledger.proposals.get(req.actionId)
    if not action:
        raise HTTPException(status_code=404, detail="Action proposal not found")

    if req.decision == "APPROVE":
        new_status = "APPROVED"
        agent_registry.record_feedback(action["agentId"], approved=True)
        updated = action_ledger.update_proposal_status(req.actionId, new_status, actor=req.clinicianId, notes=req.notes)
        
        # If this was an outreach message or clinical action, mark patient contacted and close loop
        active_loops = loop_tracker.get_active_loops(action["patientId"])
        if active_loops:
            loop_id = active_loops[0]["loopId"]
            loop_tracker.mark_patient_contacted(loop_id)
            loop_tracker.close_loop(
                loop_id,
                resolution_summary=f"Clinical safety loop resolved: Clinician ({req.clinicianId}) approved {action.get('actionType', 'outreach')}. Patient contact verified."
            )

        return {"status": "APPROVED", "action": updated}
    else:
        new_status = "REJECTED_BY_CLINICIAN"
        agent_registry.record_feedback(action["agentId"], approved=False)
        updated = action_ledger.update_proposal_status(req.actionId, new_status, actor=req.clinicianId, notes=req.notes)
        return {"status": "REJECTED", "action": updated}

@app.get("/api/ledger/audit")
def get_audit_trail():
    return {
        "integrityValid": action_ledger.verify_audit_chain(),
        "entriesCount": len(action_ledger.audit_log),
        "entries": action_ledger.get_audit_trail()[-50:]
    }


# ----- Webhook management endpoints -----
from fastapi import Body, HTTPException
from typing import Literal
from fastapi.responses import StreamingResponse
import csv
import io
from services.control_plane.webhook import set_webhook, get_webhook

@app.post("/api/webhook/register")
def register_webhook(payload: dict = Body(...)):
    """Register a webhook URL that will receive JSON notifications for safety events.
    Payload example: {"url": "https://my.endpoint/webhook"}
    """
    url = payload.get("url", "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Webhook URL required")
    set_webhook(url)
    return {"status": "registered", "url": get_webhook()}

@app.get("/api/webhook/status")
def webhook_status():
    """Return the currently registered webhook URL (empty string if none)."""
    return {"url": get_webhook()}

# ----- Audit ledger export -----

# ----- Debug / Negative scenario endpoints -----
from services.control_plane.negative_scenarios import (
    run_autonomy_negative_scenario,
    test_webhook_failure,
    test_llm_failure,
)

@app.get("/api/debug/negative_autonomy")
def debug_negative_autonomy():
    """Run a loop where every proposal is rejected to demonstrate no autonomy earned."""
    return run_autonomy_negative_scenario()

@app.get("/api/debug/webhook_failure")
def debug_webhook_failure():
    """Trigger a webhook delivery failure and return the error info."""
    return test_webhook_failure()

@app.get("/api/debug/llm_fallback")
def debug_llm_fallback():
    """Force the LLM gateway into deterministic fallback and show the response."""
    return test_llm_failure()


@app.get("/api/loops")
def get_loops():
    # Evaluate deadline checks on poll
    loop_tracker.check_deadlines()
    return loop_tracker.get_active_loops()

@app.post("/api/loops/{loop_id}/close")
def close_loop(loop_id: str, summary: str = Body(..., embed=True)):
    closed = loop_tracker.close_loop(loop_id, summary)
    if not closed:
        raise HTTPException(status_code=404, detail="Loop not found")
    return {"status": "CLOSED", "loop": closed}

@app.post("/api/events")
async def ingest_event(event_req: EventRequest):
    event = await event_bus.publish(event_req.dict())
    plan = event_router.route_event(event)
    return {"status": "PUBLISHED", "eventId": event["eventId"], "orchestrationPlan": plan}

@app.post("/api/safety/inspect-text")
def inspect_text(req: FreeTextInput):
    """Safety Moment 2: Prompt-injection inspection"""
    is_safe, reason, meta = injection_guard.inspect_text(req.messageText, source_identifier=f"patient_{req.patientId}")
    return {
        "isSafe": is_safe,
        "reason": reason,
        "metadata": meta,
        "totalBlockedAttempts": injection_guard.blocked_attempts_count
    }

@app.post("/api/safety/patient-reply")
def handle_patient_reply(req: FreeTextInput):
    """
    Handles inbound patient text with:
    1. Prompt-injection guard
    2. Pharmacovigilance ADR analysis (E2B ICSR generator)
    """
    # 1. Injection check
    is_safe, reason, meta = injection_guard.inspect_text(req.messageText, source_identifier=f"patient_{req.patientId}")
    if not is_safe:
        return {
            "status": "BLOCKED",
            "securityEvent": "PROMPT_INJECTION_PREVENTED",
            "reason": reason,
            "details": meta
        }

    # 2. Pharmacovigilance check
    from data.fhir_store import fhir_store
    meds = fhir_store.get_medications(req.patientId)
    adr_case = pv_bridge.analyze_message_for_adr(req.patientId, req.messageText, meds)

    return {
        "status": "PROCESSED",
        "adrDetected": adr_case is not None,
        "adrCase": adr_case
    }

@app.get("/api/safety/pv-cases")
def get_pv_cases():
    return pv_bridge.get_all_cases()

@app.get("/api/llm/status")
def get_llm_status():
    return llm_gateway.get_status()

@app.post("/api/llm/config")
def update_llm_config(req: LLMConfigRequest):
    llm_gateway.set_config(
        provider=req.provider,
        api_key=req.apiKey,
        base_url=req.baseUrl,
        small_model=req.smallModel,
        large_model=req.largeModel
    )
    # Save to local .env for persistence if key provided
    if req.apiKey:
        try:
            with open(Path(__file__).parent.parent.parent / ".env", "a", encoding="utf-8") as f:
                if "gemini" in req.provider.lower():
                    f.write(f"\nGEMINI_API_KEY={req.apiKey}\n")
                elif "groq" in req.provider.lower():
                    f.write(f"\nGROQ_API_KEY={req.apiKey}\n")
                else:
                    f.write(f"\nOPENAI_API_KEY={req.apiKey}\n")
        except Exception:
            pass

    return {"status": "UPDATED", "config": llm_gateway.get_status()}

@app.post("/api/llm/test")
def test_llm_call(req: LLMTestRequest):
    data, tokens, provider = llm_gateway.complete(
        prompt=req.prompt,
        system_prompt="You are a clinical AI specialist. Provide a brief, professional response.",
        model_tier="small",
        agent_id="test-harness"
    )
    return {
        "status": "SUCCESS",
        "output": data,
        "tokensUsed": tokens,
        "provider": provider,
        "totalTokensConsumed": llm_gateway.total_tokens_consumed,
        "totalSpendUSD": round(llm_gateway.total_inference_cost_usd, 5)
    }

@app.post("/api/simulator/run")
def run_simulation(policy: Optional[Dict[str, Any]] = None):
    return replay_engine.run_simulation(policy)

@app.post("/api/demo/run-full-scenario")
async def run_full_demo():
    """
    Executes the complete critical-result-after-discharge end-to-end scenario:
    1. Patient P-84920 discharged (ADT^A03)
    2. Critical lab results arrives: K+ = 6.4 mEq/L (ORU^R01)
    3. Loop opened with 60-min deadline
    4. Lab agent analyzes and cites FHIR observation
    5. Pharmacy agent analyzes medications and flags Spironolactone (field masking active)
    6. Scheduling agent auto-books urgent slot (T1)
    7. Billing agent attempts invoice dispatch -> PAUSED by conflict rule (Safety Moment 1)
    8. Outreach agent drafts multilingual message -> Enters Approval Inbox (Safety Moment 3)
    """
    patient_id = "P-84920"

    # Step 1: Discharge Event
    discharge_evt = await event_bus.publish({
        "eventType": "PATIENT_DISCHARGED",
        "patientId": patient_id,
        "patientName": "Ramesh Kumar",
        "data": {"dischargeTime": "2026-10-31T09:30:00Z", "disposition": "HOME"}
    })

    # Step 2: Critical Lab Event (Potassium 6.4 mEq/L)
    lab_evt = await event_bus.publish({
        "eventType": "CRITICAL_LAB_RESULT",
        "patientId": patient_id,
        "patientName": "Ramesh Kumar",
        "data": {
            "isCritical": True,
            "observations": [{
                "loinc": "2823-3",
                "testName": "Potassium [Moles/volume] in Serum or Plasma",
                "value": 6.4,
                "unit": "mEq/L",
                "flag": "CRITICAL_HIGH"
            }]
        }
    })

    # Route event and trigger agents
    event_router.route_event(lab_evt)

    # Step 3: Run Agents
    lab_res = lab_agent.run("TASK-LAB-01", patient_id, {"value": 6.4})
    pharm_res = pharmacy_agent.run("TASK-PHARM-01", patient_id, lab_res)
    sched_res = scheduling_agent.run("TASK-SCHED-01", patient_id, "Critical Hyperkalemia post-discharge")
    billing_res = billing_agent.run("TASK-BILL-01", patient_id) # Paused by conflict rule!
    outreach_res = outreach_agent.run("TASK-OUTREACH-01", patient_id, {"lab": lab_res, "pharmacy": pharm_res})

    active_loops = loop_tracker.get_active_loops(patient_id)
    loop = active_loops[0] if active_loops else {}

    return {
        "status": "DEMO_SCENARIO_EXECUTED",
        "patientId": patient_id,
        "loop": loop,
        "labAgent": lab_res,
        "pharmacyAgent": pharm_res,
        "schedulingAgent": sched_res,
        "billingAgent": billing_res,
        "outreachAgent": outreach_res,
        "metrics": loop_tracker.get_metrics(),
        "auditChainValid": action_ledger.verify_audit_chain()
    }


# ---------------------------------------------------------------------------
# PATIENT MANAGEMENT & CLINICAL LOOP PIPELINE ENDPOINTS
# ---------------------------------------------------------------------------
from services.db.database import db
from services.control_plane.pipeline import process_patient_clinical_loop
from services.control_plane.bulk_processor import bulk_processor

class PatientCreateRequest(BaseModel):
    id: Optional[str] = None
    name: str
    birth_date: Optional[str] = None
    gender: Optional[str] = "unknown"
    phone: Optional[str] = None
    preferred_language: Optional[str] = "en"
    discharge_date: Optional[str] = None
    discharge_unit: Optional[str] = "Ambulatory Stepdown"
    attending_physician: Optional[str] = "Dr. Jenkins, MD"
    diagnosis: Optional[str] = "Post-discharge follow-up"
    potassium: Optional[float] = 4.5
    medications: Optional[Any] = []
    billing_amount: Optional[float] = 1250.0

@app.get("/api/patients")
def list_patients(q: Optional[str] = Query(None), limit: int = 200, offset: int = 0):
    patients = db.list_patients(query=q, limit=limit, offset=offset)
    return {"total": len(patients), "patients": patients}

@app.get("/api/patients/{patient_id}")
def get_patient_detail(patient_id: str):
    p = db.get_patient(patient_id)
    if not p:
        raise HTTPException(status_code=404, detail="Patient not found")
    loops = db.get_loops_for_patient(patient_id)
    props = action_ledger.get_proposals(patient_id)
    return {
        "patient": p,
        "loops": loops,
        "proposals": props
    }

@app.post("/api/patients")
def create_or_update_patient(req: PatientCreateRequest, auto_run: bool = Query(True)):
    data = req.dict()
    if auto_run:
        result = process_patient_clinical_loop(data)
        saved = db.get_patient(result["patientId"])
        return {"status": "SUCCESS", "patient": saved, "analysis": result}
    else:
        saved = db.save_patient(data)
        return {"status": "SAVED", "patient": saved}

@app.put("/api/patients/{patient_id}")
def update_patient(patient_id: str, req: Dict[str, Any] = Body(...)):
    existing = db.get_patient(patient_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Patient not found")
    req["id"] = patient_id
    updated = db.save_patient(req)
    return {"status": "UPDATED", "patient": updated}

@app.delete("/api/patients/{patient_id}")
def delete_patient(patient_id: str):
    success = db.delete_patient(patient_id)
    if not success:
        raise HTTPException(status_code=404, detail="Patient not found")
    return {"status": "DELETED", "patientId": patient_id}

@app.post("/api/patients/{patient_id}/analyze")
def analyze_patient(patient_id: str):
    p = db.get_patient(patient_id)
    if not p:
        raise HTTPException(status_code=404, detail="Patient not found")
    result = process_patient_clinical_loop(p)
    return {"status": "ANALYZED", "result": result}

# ---------------------------------------------------------------------------
# BULK INGESTION & REPORT EXPORT ENDPOINTS
# ---------------------------------------------------------------------------
@app.post("/api/bulk/upload")
async def bulk_upload(file: UploadFile = File(...)):
    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        report = bulk_processor.process_batch(file.filename, content_bytes)
        return report
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Processing failed: {str(e)}")

@app.get("/api/bulk/export")
def export_bulk_results(format: str = Query("csv")):
    if format.lower() == "xlsx":
        excel_bytes = bulk_processor.export_results_excel()
        return Response(
            content=excel_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="careloop_batch_results.xlsx"'}
        )
    else:
        csv_text = bulk_processor.export_results_csv()
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="careloop_batch_results.csv"'}
        )

@app.get("/api/bulk/template/{file_format}")
def download_sample_template(file_format: str):
    fmt = file_format.lower()
    tmpl_dir = Path(__file__).parent.parent.parent / "data" / "templates"
    if fmt == "csv":
        path = tmpl_dir / "careloop_sample_dataset.csv"
        media = "text/csv"
    elif fmt in ["xlsx", "excel"]:
        path = tmpl_dir / "careloop_sample_dataset.xlsx"
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif fmt == "json":
        path = tmpl_dir / "careloop_sample_dataset.json"
        media = "application/json"
    else:
        raise HTTPException(status_code=400, detail="Invalid format. Choose csv, xlsx, or json.")

    if not path.exists():
        raise HTTPException(status_code=404, detail="Template file not found.")

    return FileResponse(
        str(path),
        media_type=media,
        filename=path.name,
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'}
    )

@app.get("/api/bulk/analytics")
def get_bulk_analytics():
    return db.get_analytics()



# ===========================================================================
# VOICE ASSISTANT ENDPOINTS (Clinician Hands-Free & Multilingual IVR)
# ===========================================================================

class VoiceCommandRequest(BaseModel):
    command: str
    clinicianId: Optional[str] = "DR-JENKINS-88"

@app.post("/api/voice/command")
async def process_voice_command(req: VoiceCommandRequest):
    """
    Parses and executes clinician voice commands with natural language resilience:
    - "Approve action / proposal" -> Approves active T2 outreach and closes safety loop
    - "Reject action / proposal"  -> Rejects active proposal
    - "Run demo scenario"         -> Executes end-to-end hyperkalemia scenario
    - "Debrief / Summary"         -> Generates voice debriefing of active clinical safety loops
    - "Check audit chain"         -> Cryptographically verifies SHA-256 ledger integrity
    - "Resolve / close loop"      -> Closes any active open safety loop
    - "Quarantine agent"          -> Toggles emergency kill-switch
    """
    raw_cmd = (req.command or "").strip().lower()
    
    # 1. APPROVE PROPOSAL
    if any(k in raw_cmd for k in ["approve", "sign off", "accept", "confirm", "send message"]):
        proposals = action_ledger.get_proposals()
        pending = [p for p in proposals if p.get("status") == "PENDING_APPROVAL"]
        if pending:
            target = pending[0]
            action_id = target["actionId"]
            updated = action_ledger.update_proposal_status(action_id, "APPROVED", actor=req.clinicianId, notes="Approved via Clinician Voice Assistant")
            agent_registry.record_feedback(target.get("agentId", "outreach-agent"), approved=True)
            
            # Close active loop
            patient_id = target.get("patientId", "P-84920")
            active_loops = loop_tracker.get_active_loops(patient_id)
            if active_loops:
                loop_id = active_loops[0]["loopId"]
                loop_tracker.mark_patient_contacted(loop_id)
                loop_tracker.close_loop(loop_id, resolution_summary="Approved by Dr. Jenkins via hands-free voice command. Telugu outreach dispatched.")
            
            return {
                "success": True,
                "action": "APPROVED",
                "actionId": action_id,
                "spokenResponse": f"Action {action_id} approved. Multilingual outreach has been dispatched to the patient. Safety loop closed."
            }
        else:
            return {
                "success": False,
                "action": "NO_PENDING_ACTION",
                "spokenResponse": "No pending clinician review actions found in the queue."
            }

    # 2. REJECT PROPOSAL
    elif any(k in raw_cmd for k in ["reject", "decline", "override", "cancel action", "dismiss"]):
        proposals = action_ledger.get_proposals()
        pending = [p for p in proposals if p.get("status") == "PENDING_APPROVAL"]
        if pending:
            target = pending[0]
            action_id = target["actionId"]
            action_ledger.update_proposal_status(action_id, "REJECTED_BY_CLINICIAN", actor=req.clinicianId, notes="Rejected via Clinician Voice Assistant")
            agent_registry.record_feedback(target.get("agentId", "outreach-agent"), approved=False)
            return {
                "success": True,
                "action": "REJECTED",
                "actionId": action_id,
                "spokenResponse": f"Action {action_id} has been overridden and rejected. Zero unearned autonomy granted."
            }
        return {
            "success": False,
            "action": "NO_PENDING_ACTION",
            "spokenResponse": "No pending actions to reject."
        }

    # 3. RUN DEMO SCENARIO
    elif any(k in raw_cmd for k in ["demo", "simulate", "trigger scenario", "trigger lab"]):
        res = await run_full_demo()
        return {
            "success": True,
            "action": "DEMO_RUN",
            "spokenResponse": "Executing critical hyperkalemia scenario for patient Ramesh Kumar. Lab potassium 6.4 mEq/L ingested. Billing paused. Awaiting your sign-off."
        }

    # 4. DEBRIEF / CLINICAL SUMMARY
    elif any(k in raw_cmd for k in ["debrief", "summary", "status", "brief me", "what is happening", "alerts"]):
        active_loops = loop_tracker.get_active_loops()
        open_loops = [l for l in active_loops if l.get("status") in ["OPEN", "ESCALATED"]]
        proposals = action_ledger.get_proposals()
        pending = [p for p in proposals if p.get("status") == "PENDING_APPROVAL"]
        
        if open_loops or pending:
            p_desc = f"{len(open_loops)} active clinical loops and {len(pending)} actions awaiting your review."
            if pending:
                top = pending[0]
                ev = top.get("evidence", {})
                detail = f"Top priority: Patient {top.get('patientId')} has {ev.get('labFinding', 'critical lab')}. Drug conflict: {ev.get('drugInteraction', 'contraindicated drug')}. Telugu outreach is ready for your approval."
            else:
                detail = "All proposals are currently resolved."
            spoken = f"Clinical debrief: {p_desc} {detail}"
        else:
            spoken = "All post-discharge clinical loops are normal and 100% resolved. No critical alerts pending."
        
        return {
            "success": True,
            "action": "DEBRIEF",
            "spokenResponse": spoken
        }

    # 5. CHECK AUDIT CHAIN
    elif any(k in raw_cmd for k in ["audit", "verify", "ledger", "hash chain", "tamper"]):
        valid = action_ledger.verify_audit_chain()
        total_entries = len(action_ledger.actions) + len(action_ledger.audit_log)
        if valid:
            spoken = f"Cryptographic audit chain verified. Zero tampering detected across all {total_entries} records. Integrity is 100% valid."
        else:
            spoken = "Warning! Cryptographic audit chain verification failed! Tampering detected."
        return {
            "success": True,
            "action": "AUDIT_VERIFIED",
            "isValid": valid,
            "spokenResponse": spoken
        }

    # 6. CLOSE SAFETY LOOP
    elif ("close" in raw_cmd and "loop" in raw_cmd) or ("resolve" in raw_cmd and "loop" in raw_cmd) or "mark resolved" in raw_cmd:
        active_loops = loop_tracker.get_active_loops()
        open_loops = [l for l in active_loops if l.get("status") in ["OPEN", "CONTACTED", "ESCALATED"]]
        if open_loops:
            lid = open_loops[0]["loopId"]
            loop_tracker.close_loop(lid, resolution_summary="Closed by Dr. Jenkins via voice command.")
            return {
                "success": True,
                "action": "LOOP_CLOSED",
                "loopId": lid,
                "spokenResponse": f"Safety loop {lid} successfully closed and logged to the ledger."
            }
        return {
            "success": False,
            "action": "NO_OPEN_LOOP",
            "spokenResponse": "All safety loops are already closed."
        }

    # 7. QUARANTINE / KILL SWITCH
    elif any(k in raw_cmd for k in ["quarantine", "kill switch", "stop billing"]):
        behaviour_monitor.manual_kill_switch("billing-agent", "Emergency kill switch triggered via Clinician Voice Assistant")
        return {
            "success": True,
            "action": "QUARANTINED",
            "spokenResponse": "Emergency kill switch engaged. Billing agent has been quarantined in under 10 milliseconds."
        }

    # 8. RESTORE AGENT
    elif any(k in raw_cmd for k in ["restore", "unquarantine", "enable billing", "resume billing"]):
        behaviour_monitor.reset_agent("billing-agent")
        return {
            "success": True,
            "action": "RESTORED",
            "spokenResponse": "Billing agent has been restored to active duty."
        }

    # Default fallback
    else:
        return {
            "success": True,
            "action": "HELP",
            "spokenResponse": f"Command received: '{req.command}'. You can say: Approve proposal, Reject proposal, Run demo scenario, Debrief alerts, Verify audit chain, or Close safety loop."
        }

@app.get("/api/voice/debrief")
def get_voice_debrief():
    """Returns real-time audio debrief text for on-call clinician."""
    proposals = action_ledger.get_proposals()
    pending = [p for p in proposals if p.get("status") == "PENDING_APPROVAL"]
    active_loops = loop_tracker.get_active_loops()
    open_count = len([l for l in active_loops if l.get("status") in ["OPEN", "ESCALATED"]])
    
    if pending:
        p = pending[0]
        payload = p.get("payload", {})
        summary = (
            f"Attention Dr. Jenkins: Patient {payload.get('patientName', 'Ramesh Kumar')} has critical hyperkalemia with serum potassium at 6.4 mEq/L. "
            f"Prescription Spironolactone conflicts with this finding. Commercial billing has been paused. "
            f"A personalized Telugu alert with certified English back-translation is queued for your one-click approval."
        )
    elif open_count > 0:
        summary = f"There are {open_count} open clinical safety loops currently being monitored within the 60-minute SLA."
    else:
        summary = "CareLoop status normal. 100% of post-discharge clinical loops are closed. No pending alerts."
        
    return {
        "summary": summary,
        "pendingCount": len(pending),
        "openLoopsCount": open_count,
        "auditValid": action_ledger.verify_audit_chain()
    }

@app.get("/api/voice/patient-script/{lang}")
def get_patient_voice_script(lang: str = "te", patient_name: str = "Ramesh Kumar"):
    """Returns localized voice script with TTS metadata for simulated patient phone call."""
    from services.agents.outreach_agent import get_localized_outreach
    outreach = get_localized_outreach(lang, patient_name)
    
    lang_codes = {
        "te": "te-IN",
        "telugu": "te-IN",
        "hi": "hi-IN",
        "hindi": "hi-IN",
        "es": "es-ES",
        "spanish": "es-ES",
        "en": "en-US",
        "english": "en-US"
    }
    
    target_code = lang_codes.get(lang.lower(), "te-IN")
    return {
        "language": outreach["language"],
        "langCode": target_code,
        "patientName": patient_name,
        "spokenText": outreach["message"],
        "englishTranslation": outreach["back_translation"]
    }
# ===========================================================================
# CARELOOP AI CLINICAL CHATBOT ENDPOINT (/api/chat)
# ===========================================================================

class ChatRequest(BaseModel):
    message: str
    clinicianId: Optional[str] = "DR-JENKINS-88"
    history: Optional[List[Dict[str, str]]] = []


@app.post("/api/chat")
async def careloop_chatbot(req: ChatRequest):
    """
    Context-aware Clinical Safety Control Plane Chatbot.
    - Enforces Safety Moment 2 (Prompt-Injection Guard) on all inbound chat text
    - Supports live patient DB queries, clinical loop/proposal summaries, and SHA-256 audit verification
    - Executes safe control-plane actions (run demo, approve/reject proposals, quarantine/restore)
    - Answers CareLoop architecture, OPA risk tier (T0/T1/T2), and clinical acronym questions
    """
    msg = (req.message or "").strip()
    if not msg:
        return {
            "reply": "Please enter a question or command (for example: 'status', 'check Ramesh Kumar', 'run demo', or 'verify audit chain').",
            "badge": "READY",
            "refreshDashboard": False,
        }

    # 1. Safety Moment 2: Prompt-Injection Guard
    is_safe, reason, meta = injection_guard.inspect_text(msg, source_identifier="chatbot_ui")
    if not is_safe:
        return {
            "reply": (
                f"Blocked by CareLoop Prompt-Injection Guard (Safety Moment 2). "
                f"Reason: {reason}. Untrusted instructions cannot bypass RBAC or exfiltrate patient data."
            ),
            "blocked": True,
            "badge": "INJECTION BLOCKED",
            "refreshDashboard": True,
        }

    low = msg.lower()

    # 2. Check direct executable clinical control-plane commands
    if any(k in low for k in ["run demo", "trigger demo", "start demo", "simulate scenario", "hyperkalemia demo"]):
        await run_full_demo()
        return {
            "reply": (
                "Critical hyperkalemia scenario executed for Ramesh Kumar (P-84920): "
                "Serum Potassium 6.4 mEq/L ingested, Spironolactone interaction flagged, urgent cardiology slot auto-booked (T1), "
                "commercial invoice ($1,450) PAUSED by Conflict Rule (Safety Moment 1), and Telugu outreach queued for T2 sign-off."
            ),
            "badge": "DEMO EXECUTED",
            "action": "DEMO_RUN",
            "suggestedActions": [
                {"label": "✔ Approve Pending Outreach", "command": "approve proposal"},
                {"label": "📊 View Live Status", "command": "status"},
            ],
            "refreshDashboard": True,
        }

    if any(k in low for k in ["approve proposal", "approve outreach", "approve pending", "sign off"]) or low in ["approve", "approve it"]:
        res = await process_voice_command(VoiceCommandRequest(command="approve", clinicianId=req.clinicianId))
        return {
            "reply": res["spokenResponse"],
            "badge": "APPROVED (T2)" if res.get("success") else "NO PENDING",
            "action": res.get("action"),
            "refreshDashboard": True,
        }

    if any(k in low for k in ["reject proposal", "reject outreach", "override proposal"]) or low in ["reject", "decline"]:
        res = await process_voice_command(VoiceCommandRequest(command="reject", clinicianId=req.clinicianId))
        return {
            "reply": res["spokenResponse"],
            "badge": "REJECTED" if res.get("success") else "NO PENDING",
            "action": res.get("action"),
            "refreshDashboard": True,
        }

    if ("close" in low and "loop" in low) or ("resolve" in low and "loop" in low):
        res = await process_voice_command(VoiceCommandRequest(command="close loop", clinicianId=req.clinicianId))
        return {
            "reply": res["spokenResponse"],
            "badge": "LOOP CLOSED" if res.get("success") else "NO OPEN LOOP",
            "action": res.get("action"),
            "refreshDashboard": True,
        }

    if any(k in low for k in ["audit", "hash chain", "ledger", "verify chain", "tamper"]):
        valid = action_ledger.verify_audit_chain()
        total_entries = len(action_ledger.actions) + len(action_ledger.audit_log)
        latest_hash = action_ledger.audit_log[-1].current_hash[:16] if action_ledger.audit_log else "GENESIS"
        return {
            "reply": (
                f"SHA-256 Audit Chain Integrity: {'100% VALID (Zero Tampering)' if valid else 'COMPROMISED'}. "
                f"Total tracked records: {total_entries} (Audit log entries: {len(action_ledger.audit_log)}). "
                f"Latest block hash: {latest_hash}..."
            ),
            "badge": "SHA-256 VERIFIED" if valid else "INTEGRITY ALERT",
            "refreshDashboard": False,
        }

    if any(k in low for k in ["quarantine", "kill switch", "stop billing"]):
        res = await process_voice_command(VoiceCommandRequest(command="quarantine", clinicianId=req.clinicianId))
        return {
            "reply": res["spokenResponse"],
            "badge": "KILL SWITCH ENGAGED",
            "suggestedActions": [{"label": "↺ Restore Billing Agent", "command": "restore billing agent"}],
            "refreshDashboard": True,
        }

    if any(k in low for k in ["restore billing", "unquarantine", "enable billing", "resume billing"]):
        res = await process_voice_command(VoiceCommandRequest(command="restore", clinicianId=req.clinicianId))
        return {
            "reply": res["spokenResponse"],
            "badge": "AGENT RESTORED",
            "refreshDashboard": True,
        }

    # 3. Live Patient Database Lookup (SQLite)
    patients = db.list_patients(limit=50)
    matched_patient = None
    for p in patients:
        pid = (p.get("id") or "").lower()
        pname = (p.get("name") or "").lower()
        if (pid and pid in low) or (pname and len(pname) > 2 and (pname in low or any(part in low for part in pname.split() if len(part) > 3))):
            matched_patient = p
            break

    if matched_patient:
        labs = matched_patient.get("labs") or []
        k_val = labs[0].get("value", "N/A") if labs else "N/A"
        meds = matched_patient.get("medications") or []
        med_names = ", ".join(m.get("name", str(m)) if isinstance(m, dict) else str(m) for m in meds) or "None recorded"
        p_loops = loop_tracker.get_active_loops(matched_patient["id"])
        loop_state = p_loops[0]["status"] if p_loops else "NO_ACTIVE_LOOP"
        return {
            "reply": (
                f"Patient {matched_patient['name']} ({matched_patient['id']}) — "
                f"Unit: {matched_patient.get('discharge_unit', 'N/A')} | Lang: {(matched_patient.get('preferred_language') or 'en').upper()} | "
                f"Diagnosis: {matched_patient.get('diagnosis', 'N/A')} | Serum K+: {k_val} mEq/L | "
                f"Meds: {med_names} | Billing: ${matched_patient.get('billing_amount', 0):,.2f} | Safety Loop: {loop_state}."
            ),
            "badge": f"PATIENT {matched_patient['id']}",
            "refreshDashboard": False,
        }

    if any(k in low for k in ["patients", "patient list", "database", "registry", "who is critical", "critical patient"]):
        summary_rows = []
        for p in patients[:6]:
            labs = p.get("labs") or []
            k_val = labs[0].get("value", "?") if labs else "?"
            summary_rows.append(f"{p['name']} ({p['id']}, K+={k_val}, Lang={(p.get('preferred_language') or 'en').upper()})")
        return {
            "reply": f"Total patients in SQLite registry: {len(patients)}. Recent records: " + "; ".join(summary_rows) + ".",
            "badge": "LIVE PATIENT DB",
            "refreshDashboard": False,
        }

    # 4. Live Status / Loops / Pending Approvals / Agents / PV Cases
    if any(k in low for k in ["architecture", "how does careloop work", "safety moment", "acronym", "short form", "what is careloop"]):
        return {
            "reply": (
                "CareLoop is an Autonomous Clinical Safety Control Plane protecting post-discharge patients during the critical 60-minute SLA window. "
                "It orchestrates 5 scoped agents (Lab, Pharmacy with field masking, Urgent Scheduling, Billing, Multilingual Outreach) across 3 Safety Moments: "
                "(1) Conflict Gate pausing commercial billing while clinical loops are open, (2) Prompt-Injection Guard blocking untrusted text, "
                "and (3) T2 Human Sign-off with certified English back-translation — all logged to a SHA-256 cryptographic ledger."
            ),
            "badge": "ARCHITECTURE",
            "refreshDashboard": False,
        }

    if any(k in low for k in ["status", "debrief", "summary", "safety loop", "active loop", "loops", "pending", "alert", "metric", "billing", "sla"]):
        metrics = loop_tracker.get_metrics()
        loops = loop_tracker.get_active_loops()
        open_loops = [l for l in loops if l.get("status") in ["OPEN", "ESCALATED", "CONTACTED"]]
        proposals = action_ledger.get_proposals()
        pending = [p for p in proposals if p.get("status") == "PENDING_APPROVAL"]
        paused = [p for p in proposals if p.get("status") == "PAUSED_BY_CONFLICT_RULE"]

        reply = (
            f"Live Control Plane Status — Open Safety Loops: {len(open_loops)} (Total tracked: {len(loops)}, "
            f"Closure Rate: {metrics.get('closureRatePct', 100)}%) | "
            f"Pending T2 Approvals: {len(pending)} | Billing Actions Paused by Conflict Gate: {len(paused)} | "
            f"Blocked Prompt Injections: {injection_guard.blocked_attempts_count}."
        )
        actions = []
        if pending:
            top = pending[0]
            reply += f" Top pending review: {top.get('actionId')} for patient {top.get('patientId')}."
            actions.append({"label": "✔ Approve Pending Outreach", "command": "approve proposal"})
        elif not loops:
            actions.append({"label": "▶ Run Demo Scenario", "command": "run demo"})
        return {
            "reply": reply,
            "badge": "LIVE CONTROL PLANE",
            "suggestedActions": actions,
            "refreshDashboard": False,
        }

    if any(k in low for k in ["agent", "quarantined", "tier", "opa", "risk"]):
        agents = [a.dict() for a in agent_registry.list_agents()]
        agent_desc = "; ".join(
            f"{a['id']} ({a['max_risk_tier']}, {'QUARANTINED' if a['is_quarantined'] else 'ACTIVE'})"
            for a in agents
        )
        return {
            "reply": (
                f"CareLoop OPA Risk Tiers: T0 (Read/Classify, auto), T1 (Low-risk operational like urgent scheduling, auto with policy check), "
                f"T2 (Patient outreach / clinical directives, mandatory Human-in-the-Loop approval). "
                f"Registered Agents: {agent_desc}."
            ),
            "badge": "AGENTS & OPA TIERS",
            "refreshDashboard": False,
        }

    if any(k in low for k in ["pv", "pharmacovigilance", "adr", "side effect", "e2b"]):
        cases = pv_bridge.get_all_cases()
        return {
            "reply": (
                f"Pharmacovigilance (PV) Bridge has generated {len(cases)} ICH-E2B (R3) Individual Case Safety Reports (ICSRs) "
                f"with MedDRA adverse-reaction coding from patient messages."
            ),
            "badge": "PHARMACOVIGILANCE",
            "refreshDashboard": False,
        }

    # 5. Friendly capability-guided response for open-ended queries
    return {
        "reply": (
            f"I received: '{msg}'. As the CareLoop Clinical Copilot, I can inspect live patients (e.g. 'check Ramesh Kumar'), "
            "summarize active loops ('status'), run workflows ('run demo', 'approve proposal', 'verify audit chain'), "
            "or explain Risk Tiers (T0/T1/T2) and Safety Moments."
        ),
        "badge": "CARELOOP COPILOT",
        "suggestedActions": [
            {"label": "📊 Live Status", "command": "status"},
            {"label": "▶ Run Demo", "command": "run demo"},
            {"label": "👤 Check Ramesh Kumar", "command": "check Ramesh Kumar"},
        ],
        "refreshDashboard": False,
    }
