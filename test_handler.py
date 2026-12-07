import pytest
from decimal import Decimal
from datetime import datetime
from handler import execute_action, handle_webhook

def test_ingest_mp_ipn_settlement_standard():
    """
    Requirement 1: Test primary action 'ingest_mp_ipn_settlement' with specific sample payload.
    Verifies numeric invariants for MDR calculation and discrepancy detection.
    """
    payload = {
        "payment_id": 9876543210,
        "collector_id": 123456789,
        "transaction_amount": 1500.0,
        "net_received_amount": 1445.5,
        "liberation_schedule": "D+0",
        "marketplace_fee_percentage": 3.5,
        "pix_instant_transfer": True,
        "payment_method_id": "pix"
    }
    tenant_ctx = {"access_token": "TEST_TOKEN_123"}
    
    result = execute_action("ingest_mp_ipn_settlement", payload, tenant_ctx)
    
    # Calculation Logic: 
    # Base PIX (0.99%) + D+0 Advance (2.50%) = 3.49%
    # 1500 * 0.0349 = 52.35 (MDR Fee)
    # 1500 - 52.35 = 1447.65 (Expected Net)
    # 1445.5 - 1447.65 = -2.15 (Discrepancy)
    
    assert result["status"] == "success"
    assert result["payment_id"] == 9876543210
    assert result["calculated_mdr_fee"] == 52.35
    assert result["expected_net_amount"] == 1447.65
    assert result["discrepancy"] == -2.15
    assert result["sync_status"] == "live_api_synced"
    assert "timestamp" in result
    
    # Verify ISO format timestamp
    datetime.fromisoformat(result["timestamp"])

def test_secondary_actions_and_edge_cases():
    """
    Requirement 2: Test secondary actions with realistic B2B edge-case values.
    Covers 'calculate_vendor_net_split' and 'reconcile_d0_liberation_ledger'.
    """
    # Case A: Split with Credit Card (Checkout Transparente) and D+14 schedule
    split_payload = {
        "transaction_amount": 2000.0,
        "marketplace_fee_percentage": 5.0,
        "liberation_schedule": "D+14",
        "payment_method_id": "credit_card"
    }
    # Base CC (4.99%) + D+14 (1.20%) = 6.19%
    # MDR = 2000 * 0.0619 = 123.80
    # Platform Fee = 2000 * 0.05 = 100.00
    # Vendor Payout = 2000 - 123.80 - 100.00 = 1776.20
    
    split_res = execute_action("calculate_vendor_net_split", split_payload, {})
    assert split_res["mdr_fee"] == 123.80
    assert split_res["platform_fee"] == 100.00
    assert split_res["vendor_payout"] == 1776.20
    assert split_res["split_waterfall_valid"] is True

    # Case B: Ledger reconciliation for high volume
    ledger_payload = {
        "collector_id": 555666,
        "transaction_amount": 5000.0  # Total volume = 5000 * 10 = 50000
    }
    # Advance cost = 50000 * 0.025 = 1250.0
    # Net = 50000 - 1250 = 48750.0
    
    ledger_res = execute_action("reconcile_d0_liberation_ledger", ledger_payload, None)
    assert ledger_res["ledger_total_volume"] == 50000.0
    assert ledger_res["d0_advance_financing_cost"] == 1250.0
    assert ledger_res["total_liberated_d0"] == 48750.0
    assert ledger_res["reconciliation_status"] == "balanced"

def test_handle_webhook_routing():
    """
    Requirement 3: Test handle_webhook with realistic event payloads.
    Verifies event classification and routing logic.
    """
    tenant_ctx = {"access_token": "MP_SECURE_KEY"}
    
    # Test Payment Event -> ingest_mp_ipn_settlement
    payment_event = handle_webhook("payment.updated", {"payment_id": 101, "transaction_amount": 100}, tenant_ctx)
    assert payment_event["handled"] is True
    assert payment_event["mapped_action"] == "ingest_mp_ipn_settlement"
    assert payment_event["execution_result"]["payment_id"] == 101

    # Test Split Event -> calculate_vendor_net_split
    split_event = handle_webhook("vendor_payout.created", {"transaction_amount": 500}, tenant_ctx)
    assert split_event["mapped_action"] == "calculate_vendor_net_split"
    assert split_event["execution_result"]["gross_amount"] == 500.0

    # Test Settlement Event -> reconcile_d0_liberation_ledger
    settle_event = handle_webhook("settlement.report_ready", {"transaction_amount": 200}, tenant_ctx)
    assert settle_event["mapped_action"] == "reconcile_d0_liberation_ledger"
    assert settle_event["execution_result"]["ledger_total_volume"] == 2000.0

def test_boundary_and_invalid_inputs():
    """
    Requirement 4: Boundary / zero / invalid value resilience.
    """
    # Boundary: Zero amount
    zero_payload = {"transaction_amount": 0.0, "payment_method_id": "pix"}
    zero_res = execute_action("calculate_vendor_net_split", zero_payload, {})
    assert zero_res["vendor_payout"] == 0.0
    assert zero_res["mdr_fee"] == 0.0

    # Boundary: Negative payout floor (High fees exceeding amount)
    # Amount 10, Platform Fee 95% (9.50), MDR CC D+0 (7.49% -> 0.75)
    # 10 - 9.50 - 0.75 = -0.25 -> should floor to 0.00
    loss_payload = {
        "transaction_amount": 10.0,
        "marketplace_fee_percentage": 95.0,
        "liberation_schedule": "D+0",
        "payment_method_id": "credit_card"
    }
    loss_res = execute_action("calculate_vendor_net_split", loss_payload, {})
    assert loss_res["vendor_payout"] == 0.0

    # Invalid: Non-dict payload
    with pytest.raises(ValueError, match="Payload must be a dictionary"):
        execute_action("ingest_mp_ipn_settlement", "not_a_dict", {})

    # Invalid: Missing keys in payload (should use defaults in handler)
    empty_res = execute_action("ingest_mp_ipn_settlement", {}, {})
    assert empty_res["status"] == "success"
    assert empty_res["transaction_amount"] == 1500.0  # Default value
    assert empty_res["sync_status"] == "offline_simulated"

def test_mdr_fee_logic_variations():
    """
    Additional coverage for the calculate_mdr_fee internal logic via execute_action.
    """
    # Point/QR + D+30 (No advance fee)
    # Base 1.99% + 0% = 1.99%
    payload = {
        "transaction_amount": 1000.0,
        "payment_method_id": "point_smart",
        "liberation_schedule": "D+30"
    }
    res = execute_action("ingest_mp_ipn_settlement", payload, {})
    assert res["calculated_mdr_fee"] == 19.90

    # Unknown payment type (defaults to CC rate) + D+14
    # Base 4.99% + 1.20% = 6.19%
    payload_unknown = {
        "transaction_amount": 1000.0,
        "payment_method_id": "crypto_debit",
        "liberation_schedule": "D+14"
    }
    res_unknown = execute_action("ingest_mp_ipn_settlement", payload_unknown, {})
    assert res_unknown["calculated_mdr_fee"] == 61.90