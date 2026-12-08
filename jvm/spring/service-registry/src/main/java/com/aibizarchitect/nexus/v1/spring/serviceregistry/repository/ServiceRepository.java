package com.aibizarchitect.nexus.v1.spring.serviceregistry.repository;

import java.util.List;
import java.util.Optional;

import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;
import org.springframework.stereotype.Repository;

import com.aibizarchitect.nexus.v1.spring.serviceregistry.entity.Framework;
import com.aibizarchitect.nexus.v1.spring.serviceregistry.entity.Service;
import com.aibizarchitect.nexus.v1.spring.serviceregistry.entity.ServiceType;

@Repository
public interface ServiceRepository extends JpaRepository<Service, Long> {
    Optional<Service> findByName(String name);

    List<Service> findByFramework(Framework framework);

    List<Service> findByFramework_Id(Long frameworkId);

    List<Service> findByType(ServiceType type);

    List<Service> findByType_Id(Long serviceTypeId);

    List<Service> findByStatus(String status);

    @Query("SELECT s FROM Service s JOIN s.serviceDependenciesAsConsumer d WHERE d.id = :serviceId")
    List<Service> findDependents(Long serviceId);

    /**
     * Serialize registrations of one service name for the rest of the current
     * transaction.
     *
     * <p>Registration reads the service by name and inserts it when absent — a
     * check-then-act pair. Two first registrations of the same new name both
     * pass the check, so the slower insert trips the UNIQUE(name) constraint
     * and that caller gets a 500. The lock is released when the transaction
     * commits or rolls back, so the second caller reads the row the first one
     * committed and updates it instead of colliding.</p>
     *
     * <p>Advisory locks are per-database, so the lock also holds across
     * registry instances. A hashtext() collision only serializes two unrelated
     * names; it never merges them.</p>
     */
    @Query(value = "SELECT pg_advisory_xact_lock(hashtext(:serviceName))", nativeQuery = true)
    void lockRegistrationName(@Param("serviceName") String serviceName);

    List<Service> findByParentService(Service parentService);

    List<Service> findByParentService_Id(Long parentServiceId);

    List<Service> findByParentServiceIsNull();

    org.springframework.data.domain.Page<Service> findByFramework(Framework framework, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByFramework_Id(Long frameworkId, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByType(ServiceType type, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByType_Id(Long serviceTypeId, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByStatus(String status, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByParentService(Service parentService, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByParentService_Id(Long parentServiceId, org.springframework.data.domain.Pageable pageable);
    org.springframework.data.domain.Page<Service> findByParentServiceIsNull(org.springframework.data.domain.Pageable pageable);
}
