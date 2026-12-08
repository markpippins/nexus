package com.aibizarchitect.nexus.v1.spring.serviceregistry.service;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.util.concurrent.TimeUnit;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.ArgumentCaptor;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.data.redis.connection.RedisConnection;
import org.springframework.data.redis.connection.RedisConnectionFactory;
import org.springframework.data.redis.core.RedisTemplate;
import org.springframework.data.redis.core.SetOperations;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.ValueOperations;

import com.aibizarchitect.nexus.v1.dto.ServiceStatus;
import com.aibizarchitect.nexus.v1.dto.ServiceStatus.HealthState;
import com.aibizarchitect.nexus.v1.spring.serviceregistry.repository.StatusEventRepository;
import com.fasterxml.jackson.databind.ObjectMapper;

/**
 * The status cache is what discovery reads and what the operations dashboard
 * shows. A heartbeat is the service proving it is alive, so the entry it
 * creates has to say HEALTHY; the first one used to say UNKNOWN and only the
 * next heartbeat corrected it, which published a live service as unknown for a
 * whole heartbeat interval.
 *
 * Redis is mocked at the template level: the assertions are about the status
 * object the service writes and the shape of the heartbeat it records.
 */
@ExtendWith(MockitoExtension.class)
class ServiceStatusCacheServiceTest {

    private static final String SERVICE = "test-service";
    private static final String STATUS_KEY = "service:status:" + SERVICE;
    private static final String HEARTBEAT_KEY = "service:heartbeat:" + SERVICE;

    @Mock
    private RedisTemplate<String, Object> redisTemplate;

    @Mock
    private StringRedisTemplate stringRedisTemplate;

    @Mock
    private ObjectMapper objectMapper;

    @Mock
    private StatusEventRepository statusEventRepository;

    @Mock
    private ValueOperations<String, Object> objectValues;

    @Mock
    private ValueOperations<String, String> stringValues;

    @Mock
    private SetOperations<String, String> setOperations;

    @Mock
    private RedisConnectionFactory connectionFactory;

    @Mock
    private RedisConnection connection;

    private ServiceStatusCacheService cacheService;

    @BeforeEach
    void setUp() throws Exception {
        when(redisTemplate.opsForValue()).thenReturn(objectValues);
        when(stringRedisTemplate.opsForValue()).thenReturn(stringValues);
        when(stringRedisTemplate.opsForSet()).thenReturn(setOperations);
        when(stringRedisTemplate.getConnectionFactory()).thenReturn(connectionFactory);
        when(connectionFactory.getConnection()).thenReturn(connection);
        when(connection.ping()).thenReturn("PONG");
        when(objectMapper.writeValueAsString(any())).thenReturn("{}");
        when(stringRedisTemplate.hasKey("service:maintenance:" + SERVICE)).thenReturn(false);

        cacheService = new ServiceStatusCacheService(
                redisTemplate, stringRedisTemplate, objectMapper, statusEventRepository);
    }

    @Test
    void firstHeartbeatCreatesTheStatusHealthy() {
        // No cache entry yet: this is the creation path.
        when(objectValues.get(STATUS_KEY)).thenReturn(null);

        cacheService.recordHeartbeat(SERVICE, 7L);

        ArgumentCaptor<ServiceStatus> written = ArgumentCaptor.forClass(ServiceStatus.class);
        verify(objectValues).set(eq(STATUS_KEY), written.capture(), eq(300L), eq(TimeUnit.SECONDS));

        ServiceStatus status = written.getValue();
        assertEquals(HealthState.HEALTHY, status.getHealthState(),
                "a heartbeat proves the service is alive, so its first cache entry is HEALTHY");
        assertEquals(SERVICE, status.getServiceName());
        assertEquals(7L, status.getServiceId());
        verify(stringValues).set(eq(HEARTBEAT_KEY), any(String.class), eq(60L), eq(TimeUnit.SECONDS));
    }

    @Test
    void heartbeatOnAnExistingEntryKeepsItHealthy() {
        ServiceStatus existing = ServiceStatus.createInitial(7L, SERVICE, null);
        existing.setHealthState(HealthState.UNKNOWN);
        when(objectValues.get(STATUS_KEY)).thenReturn(existing);

        cacheService.recordHeartbeat(SERVICE, 7L);

        ArgumentCaptor<ServiceStatus> written = ArgumentCaptor.forClass(ServiceStatus.class);
        verify(objectValues).set(eq(STATUS_KEY), written.capture(), eq(300L), eq(TimeUnit.SECONDS));
        assertEquals(HealthState.HEALTHY, written.getValue().getHealthState());
    }
}
