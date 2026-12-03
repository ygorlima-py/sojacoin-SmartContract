// SPDX-License-Identifier: MIT
pragma solidity ^0.8.27;

import {SojaCoinStorage} from "../src/contracts/storage/SojaCoinStorage.sol";
import {SojaCoin} from "../src/contracts/SojaCoin.sol";
import {UnitRegistry} from "../src/contracts/UnitRegistry.sol";
import {SojaCoinTestBase} from "./helpers/SojaCoinTestBase.sol";

/// @dev Represents the previously deployed deposits module identifier.
contract LegacyDepositsIdentifier {
    function moduleIdentifier() external pure returns (bytes32) {
        return keccak256("SojaCoin.Deposits.v2");
    }
}

/// @notice Verifies complete receipts and their atomic failure behavior.
contract CompleteReceiptTest is SojaCoinTestBase {
    bytes32 private constant INVOICE_KEY = keccak256("invoice key");
    bytes32 private constant INVOICE_PDF = keccak256("invoice PDF");

    function test_newCoinRejectsLegacyDepositsModule() public {
        LegacyDepositsIdentifier legacyModule = new LegacyDepositsIdentifier();
        address administration = coin.administrationModule();
        address cpr = coin.cprModule();
        address services = coin.servicesModule();
        address locks = coin.locksModule();
        address redemptions = coin.redemptionsModule();
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "Invalid module type"));
        new SojaCoin(
            address(this),
            administration,
            address(legacyModule),
            cpr,
            services,
            locks,
            redemptions
        );
    }

    function test_completeReceiptRegistersAllDataAndCanEnterBatch() public {
        bytes32 ticketHash = keccak256("complete ticket");
        vm.prank(receiver);
        uint256 depositId = coin.registerCompleteReceipt(
            producer, 1, CROP_YEAR, _ticket(1_000, 100, 50, ticketHash), INVOICE_KEY, INVOICE_PDF
        );

        _eq(depositId, 1, "deposit ID");
        _eq(coin.registeredInventoryMg(), 850 * 1_000_000, "net inventory");
        _eq(registry.registeredInventoryMg(), 850 * 1_000_000, "unit inventory");
        _eq(coin.depositCountByTaxInvoice(INVOICE_KEY), 1, "invoice count");
        require(coin.weighingTicketUsed(ticketHash), "ticket recorded");
        require(coin.taxInvoicePdfHashByDeposit(depositId) == INVOICE_PDF, "PDF hash recorded");

        uint256[] memory depositIds = new uint256[](1);
        depositIds[0] = depositId;
        vm.prank(issuer);
        uint256 batchId = batches.createIssuanceBatch(depositIds, block.timestamp + 1 days);
        require(batchId != 0, "complete receipt is eligible for a batch");
    }

    function test_sameInvoiceCanCoverDistinctReceipts() public {
        vm.prank(receiver);
        uint256 first = coin.registerCompleteReceipt(
            producer, 1, CROP_YEAR, _ticket(1_000, 0, 0, keccak256("first ticket")), INVOICE_KEY, INVOICE_PDF
        );
        vm.prank(receiver);
        uint256 second = coin.registerCompleteReceipt(
            producer, 1, CROP_YEAR, _ticket(2_000, 0, 0, keccak256("second ticket")), INVOICE_KEY, INVOICE_PDF
        );

        _eq(coin.depositCountByTaxInvoice(INVOICE_KEY), 2, "shared invoice count");
        require(coin.taxInvoicePdfHashByDeposit(first) == INVOICE_PDF, "first PDF hash");
        require(coin.taxInvoicePdfHashByDeposit(second) == INVOICE_PDF, "second PDF hash");
        _eq(registry.registeredInventoryMg(), 3_000 * 1_000_000, "both receipts counted");
    }

    function test_duplicateTicketRevertsWithoutOpeningAnotherReceipt() public {
        bytes32 ticketHash = keccak256("duplicate ticket");
        vm.prank(receiver);
        coin.registerCompleteReceipt(producer, 1, CROP_YEAR, _ticket(1_000, 0, 0, ticketHash), INVOICE_KEY, INVOICE_PDF);

        vm.expectRevert(abi.encodeWithSignature("Error(string)", "Weighing ticket has already been used"));
        vm.prank(receiver);
        coin.registerCompleteReceipt(producer, 1, CROP_YEAR, _ticket(1_000, 0, 0, ticketHash), INVOICE_KEY, INVOICE_PDF);
        _eq(coin.nextDepositId(), 1, "opening reverted");
        _eq(coin.pendingDeposits(producer), 1, "pending count unchanged");
        _eq(registry.pendingDepositsByUnit(1), 1, "unit pending count unchanged");
        _eq(registry.registeredInventoryMg(), 1_000 * 1_000_000, "inventory unchanged");
    }

    function test_invalidInvoiceRevertsWeighingAndOpening() public {
        bytes32 ticketHash = keccak256("rollback ticket");
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "Invalid tax invoice hash"));
        vm.prank(receiver);
        coin.registerCompleteReceipt(producer, 1, CROP_YEAR, _ticket(1_000, 0, 0, ticketHash), bytes32(0), INVOICE_PDF);
        _eq(coin.nextDepositId(), 0, "deposit ID reverted");
        _eq(registry.pendingDepositsByUnit(1), 0, "unit pending reverted");
        _eq(registry.registeredInventoryMg(), 0, "inventory reverted");
        require(!coin.weighingTicketUsed(ticketHash), "ticket remains available");
    }

    function test_missingInvoicePdfAndUnauthorizedSenderAreRejected() public {
        SojaCoinStorage.WeighingTicket memory ticket = _ticket(1_000, 0, 0, keccak256("guard ticket"));
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "Invalid tax invoice PDF hash"));
        vm.prank(receiver);
        coin.registerCompleteReceipt(producer, 1, CROP_YEAR, ticket, INVOICE_KEY, bytes32(0));

        vm.expectRevert(UnitRegistry.InsufficientOperationalPermission.selector);
        vm.prank(creditor);
        coin.registerCompleteReceipt(producer, 1, CROP_YEAR, ticket, INVOICE_KEY, INVOICE_PDF);
        _eq(coin.nextDepositId(), 0, "no receipt opened");
    }
}
