"""
Startup service for handling system initialization and recovery
Ensures the system can resume operations after network/power interruptions
"""

import asyncio
from datetime import datetime
import structlog

# Handle imports differently when run as a script vs module
try:
    from ..database import (
        ensure_redis_healthy,
        get_redis,
        get_mongodb,
        get_mysql_session,
        safe_redis_op,
    )
    from .scanner import ScannerService  # Same directory
    from ..config import settings
except ImportError:
    # When run as a script, use absolute imports
    import sys
    from pathlib import Path
    sys.path.append(str(Path(__file__).parents[2]))  # Go up two levels to app/

    from database import (
        ensure_redis_healthy,
        get_redis,
        get_mongodb,
        get_mysql_session,
        safe_redis_op,
    )
    from services.scanner import ScannerService
    from config import settings

# Additional imports needed for validation
from sqlalchemy import text

logger = structlog.get_logger()

# ── Redis keys and hash field names ──────────────────────────────────
# Declared once so the startup writer and its readers cannot drift
# (Sonar python:S1192).
SYSTEM_STATUS_KEY = "system:status"
FIELD_STATUS = "status"
FIELD_VERSION = "version"
FIELD_STARTUP_TIME = "startup_time"


class StartupService:
    """
    Handles system startup, recovery, and initialization
    
    Key responsibilities:
    - Resume interrupted scans
    - Validate database connections
    - Cleanup stale data
    - Initialize system state
    """
    
    def __init__(self):
        self.scanner_service = ScannerService()
    
    async def initialize_system(self):
        """
        Complete system initialization sequence
        Called during application startup
        """
        logger.info("Starting system initialization")
        
        try:
            # 1. Validate database connections
            await self._validate_connections()
            
            # 2. Resume any interrupted scans
            await self._resume_interrupted_operations()
            
            # 3. Cleanup old data
            await self._cleanup_stale_data()
            
            # 4. Initialize system state
            await self._initialize_system_state()
            
            logger.info("System initialization completed successfully")
            
        except Exception as e:
            logger.error("System initialization failed", error=str(e))
            raise
    
    async def _validate_connections(self):
        """Validate that all database connections are working"""
        # Test Redis — heal the client first if the connection was lost
        if await ensure_redis_healthy():
            logger.info("Redis connection validated")
        else:
            logger.warning("Redis connection failed")
        
        # Test MongoDB
        try:
            mongodb = get_mongodb()
            await mongodb.command("ping")
            logger.info("MongoDB connection validated")
        except Exception as e:
            logger.warning("MongoDB connection failed", error=str(e))
        
        # Test MySQL
        try:
            session = await get_mysql_session()
            try:
                await session.execute(text("SELECT 1"))
                logger.info("MySQL connection validated")
            finally:
                await session.close()
        except Exception as e:
            logger.warning("MySQL connection failed", error=str(e))
    
    async def _resume_interrupted_operations(self):
        """Resume any operations that were interrupted"""
        logger.info("Checking for interrupted operations")
        
        try:
            # Resume interrupted scans
            resumed_scans = await self.scanner_service.resume_failed_scans()
            
            if resumed_scans > 0:
                logger.info("Resumed interrupted scans", count=resumed_scans)
            else:
                logger.info("No interrupted scans found")
            
            # TODO: Resume other types of operations (indexing, etc.)
            
        except Exception as e:
            logger.error("Failed to resume interrupted operations", error=str(e))
            # Don't raise - system can continue without resuming
    
    async def _cleanup_stale_data(self):
        """Cleanup old/stale data from databases"""
        logger.info("Cleaning up stale data")
        
        try:
            # Cleanup old scan states
            cleaned_scans = await self.scanner_service.cleanup_old_scan_states()
            
            # Cleanup old Redis keys
            await self._cleanup_redis_keys()
            
            # TODO: Cleanup old MongoDB temporary data
            
            logger.info("Stale data cleanup completed", cleaned_scans=cleaned_scans)
            
        except Exception as e:
            logger.warning("Stale data cleanup failed", error=str(e))
            # Don't raise - system can continue
    
    async def _cleanup_redis_keys(self):
        """Cleanup old Redis keys"""
        redis_client = get_redis()
        
        # Cleanup old temporary keys
        temp_keys = await safe_redis_op(
            lambda: redis_client.keys("temp:*"),
            default=[],
            operation="startup.cleanup.temp_keys",
        )
        if temp_keys:
            await safe_redis_op(
                lambda: redis_client.delete(*temp_keys),
                default=0,
                operation="startup.cleanup.temp_delete",
            )
            logger.debug("Cleaned up temporary Redis keys", count=len(temp_keys))
        
        # Cleanup old lock keys (in case they weren't properly released)
        lock_keys = await safe_redis_op(
            lambda: redis_client.keys("lock:*"),
            default=[],
            operation="startup.cleanup.lock_keys",
        )
        for lock_key in lock_keys:
            # Check if lock is older than 1 hour
            ttl = await safe_redis_op(
                lambda lk=lock_key: redis_client.ttl(lk),
                default=-2,
                operation="startup.cleanup.lock_ttl",
            )
            if ttl == -1:  # No expiration set
                await safe_redis_op(
                    lambda lk=lock_key: redis_client.delete(lk),
                    default=0,
                    operation="startup.cleanup.lock_delete",
                )
                logger.debug("Cleaned up stale lock key", key=lock_key)
    
    async def _initialize_system_state(self):
        """Initialize system state and configuration"""
        logger.info("Initializing system state")
        
        redis_client = get_redis()
        
        # Set system startup timestamp
        startup_time = datetime.utcnow().isoformat()
        await safe_redis_op(
            lambda: redis_client.set("system:startup_time", startup_time),
            default=None,
            operation="startup.init.startup_time",
        )
        
        # Initialize system status
        system_status = {
            FIELD_STATUS: "running",
            FIELD_VERSION: "2.0.0",
            FIELD_STARTUP_TIME: startup_time,
            "active_scans": 0,
            "total_files_indexed": 0  # TODO: Get from MongoDB
        }
        
        await safe_redis_op(
            lambda: redis_client.hset(SYSTEM_STATUS_KEY, mapping=system_status),
            default=None,
            operation="startup.init.status",
        )
        
        # Set system configuration from settings
        config_data = {
            "max_concurrent_scans": settings.max_concurrent_scans,
            "scan_batch_size": settings.scan_batch_size,
            "max_file_size_mb": settings.max_file_size_mb,
            "supported_extensions": ",".join(settings.supported_extensions)
        }
        
        await safe_redis_op(
            lambda: redis_client.hset("system:config", mapping=config_data),
            default=None,
            operation="startup.init.config",
        )
        
        logger.info("System state initialized")
    
    async def get_system_status(self) -> dict:
        """Get current system status"""
        redis_client = get_redis()
        
        # Get basic system status
        status_data = await safe_redis_op(
            lambda: redis_client.hgetall(SYSTEM_STATUS_KEY),
            default={},
            operation="startup.status.system",
        )
        
        # Get active scan count
        active_scan_keys = await safe_redis_op(
            lambda: redis_client.keys("scan:state:*"),
            default=[],
            operation="startup.status.scan_keys",
        )
        active_scans = 0
        
        for key in active_scan_keys:
            scan_data = await safe_redis_op(
                lambda k=key: redis_client.hgetall(k),
                default={},
                operation="startup.status.scan_state",
            )
            if scan_data.get(FIELD_STATUS) == "running":
                active_scans += 1
        
        # Get database statistics
        mongodb = get_mongodb()
        total_files = await mongodb.file_metadata.count_documents({})
        total_directories = await mongodb.directory_metadata.count_documents({})
        
        return {
            "system_status": status_data.get(FIELD_STATUS, "unknown"),
            FIELD_VERSION: status_data.get(FIELD_VERSION, "unknown"),
            FIELD_STARTUP_TIME: status_data.get(FIELD_STARTUP_TIME),
            "active_scans": active_scans,
            "total_files_indexed": total_files,
            "total_directories": total_directories,
            "uptime_seconds": self._calculate_uptime(status_data.get(FIELD_STARTUP_TIME))
        }
    
    def _calculate_uptime(self, startup_time_str: str) -> int:
        """Calculate system uptime in seconds"""
        if not startup_time_str:
            return 0
        
        try:
            startup_time = datetime.fromisoformat(startup_time_str)
            uptime = datetime.utcnow() - startup_time
            return int(uptime.total_seconds())
        except ValueError:
            return 0
    
    async def graceful_shutdown(self):
        """Handle graceful system shutdown"""
        logger.info("Starting graceful shutdown")
        
        try:
            redis_client = get_redis()
            
            # Mark system as shutting down
            await safe_redis_op(
                lambda: redis_client.hset(SYSTEM_STATUS_KEY, FIELD_STATUS, "shutting_down"),
                default=None,
                operation="startup.shutdown.status",
            )
            
            # TODO: Stop active scans gracefully
            # TODO: Save current state
            # TODO: Close database connections
            
            logger.info("Graceful shutdown completed")
            
        except Exception as e:
            logger.error("Error during graceful shutdown", error=str(e))