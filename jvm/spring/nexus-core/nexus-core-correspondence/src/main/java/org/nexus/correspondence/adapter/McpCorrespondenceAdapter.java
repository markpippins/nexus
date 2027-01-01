package org.nexus.correspondence.adapter;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.model.CorrespondenceModels.Envelope;
import org.nexus.correspondence.model.CorrespondenceModels.Receipt;
/** MCP-shaped adapter deliberately contains no separate business path. */
public final class McpCorrespondenceAdapter { private final CorrespondenceService service; public McpCorrespondenceAdapter(CorrespondenceService s){service=s;} public Receipt submitObservationReport(Envelope e,String origin){return service.intake(e,origin,"mcp");} }
